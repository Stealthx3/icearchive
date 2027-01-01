"""The check: compare everything stored with Discord, and remove what was deleted there.

A member can delete a message of any age while capture is stopped, and Discord keeps no list of
deletions. So every start owes each channel a check of its whole stored history, newest first
(``docs/design/live-engine.md``, section 1; what is owed: :mod:`icearchive.store.checks`).

**Nothing is removed because a page doesn't have it.** That is only a suspicion. Discord is asked
for that one message, and it is removed only if the answer is "unknown message" *and*, asked right
after, the channel's history can still be read. With any other answer nothing changes, the position
stays in front of that page, and the check stays owed. Because removing is final, Discord is asked
once more after the permission was confirmed.

**What is stored is read before Discord is asked,** so a message that is stored in between can't
look like a missing one. Nor can one stored just before: Discord's answers may lag.

**A message in a shape nobody understands is there.** It is never taken for deleted, and many of
them don't stop a check, as they stop the backfill: the older messages must still lose what was
deleted. Such a channel doesn't end as finished, though, but as not understood.

**Off the admin's list** a channel loses what was deleted and gets newer versions of what is
stored, but no message that the archive doesn't have.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import Concatenate, ParamSpec, TypeVar

from icearchive.capture.channels import is_listed
from icearchive.capture.reader import MAX_MALFORMED, Outcome, Page, Reader, stretch
from icearchive.capture.source import (
    ChannelGoneError,
    ChannelUnreadableError,
    Malformed,
    MessageGoneError,
    RateLimitedError,
    SourceError,
    SourceUnavailableError,
    UnexpectedDataError,
)
from icearchive.model import Channel, Message
from icearchive.store.archive import Archive, ChannelSaved, Edge, StoredChannel, StoreError
from icearchive.store.checks import Checks, CheckState

log = logging.getLogger(__name__)
P = ParamSpec("P")
T = TypeVar("T")

STORED_AT_ONCE = 1000  # IDs and edit times read from the store for one page
MANY_DELETED = 100  # in one channel and check: worth a loud warning


class Check(Reader):
    """One pass: every channel that is owed a check, or due for a routine one, once each. So one
    that can't be read never keeps the others waiting.

    A pass takes it that the program was just started, and owes every channel a check. Something
    that runs passes in a loop must owe them only at its start and at a gap, or everything is
    compared again each time (``docs/PLAN.md``)."""

    async def _run(self) -> None:
        # Whatever happened since the last run was missed. First of all, so a stop can't lose it.
        await self._checks(Checks.owe)
        await self._store(Archive.remove_who_left)
        for channel_id in await self._store(Archive.unfinished_deletions):
            await self._mark_deleted(channel_id)
        await self._take_off_the_list()
        try:
            await self._need_content()
            listing = await self._ask(self.source.channels)
            self._note_nameless(listing)
            visible = {c.id: c for c in listing.channels}
            stored = {c.id: c for c in await self._store(Archive.stored_channels)}
            named, not_saved = await self._save_names(stored, visible)
            for state in await self._checks(Checks.due):
                channel = stored.get(state.channel_id)
                if channel is None:
                    continue  # stored since; the next pass has it
                if channel.id in not_saved:
                    self.report.channels[channel.id] = Outcome.FAILED
                    continue
                wanted = channel.listed and self._is_listed(visible.get(channel.id) or channel)
                try:
                    self.report.channels[channel.id] = await self._channel(
                        channel, state, wanted, channel.id in named
                    )
                except SourceUnavailableError as exc:
                    log.warning("the check of channel %s stopped for now: %s", channel.id, exc)
                    self.report.channels[channel.id] = Outcome.FAILED
                    # If Discord doesn't answer this either, it isn't about the channel.
                    try:
                        await self._asked(1, self.source.guild)
                    except SourceUnavailableError:
                        raise
                    except SourceError:
                        pass  # odd, but an answer
        finally:  # writing a deletion down doesn't need Discord
            again, self._not_written = self._not_written, []
            for channel_id in again:
                await self._mark_deleted(channel_id, tries=1)
            await self._settle_outcomes()
            await self._name_refused()
            await self._try_to_store("mentions of who left", Archive.forget_mentions)

    def _is_listed(self, channel: Channel | StoredChannel) -> bool:
        return is_listed(channel, frozenset(self.listed))

    async def _save_names(
        self,
        stored: dict[int, StoredChannel],
        visible: dict[int, Channel],
    ) -> tuple[set[int], set[int]]:
        """Store the current names, off the list, too: there the backfill would store them later.

        Returns whose name is stored, and what mustn't be compared in this pass: threads whose
        name the store refused, and the channels their messages are in."""
        named: set[int] = set()
        not_saved: set[int] = set()
        for channel in sorted(stored.values(), key=lambda c: (c.is_thread, c.id)):
            seen = visible.get(channel.id)
            if seen is None:
                continue
            wanted = self._is_listed(seen)
            saved = await self._try_to_store(
                f"name of channel {channel.id}",
                Archive.save_channel,
                seen,
                None if wanted else False,
            )
            if saved is None and channel.is_thread:
                not_saved.add(channel.id)
                if channel.parent_id is not None:
                    not_saved.add(channel.parent_id)
            if channel.listed and wanted and saved is ChannelSaved.STORED:
                named.add(channel.id)
        return named, not_saved

    async def _checks(
        self, call: Callable[Concatenate[Checks, P], T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        return await self._store(lambda archive: call(Checks(archive), *args, **kwargs))

    async def _channel(
        self, channel: StoredChannel, state: CheckState, wanted: bool, named: bool
    ) -> Outcome:
        """``wanted``: on the admin's list. ``named``: its current name was stored in this pass."""
        if channel.is_thread and channel.parent_id in self._deleted:
            return Outcome.DELETED
        try:
            understood = await self._compare(channel.id, state, wanted, named)
        except ChannelGoneError as gone:
            if not await self._certainly_deleted(channel.id, gone):
                await self._checks(Checks.unreadable, channel.id)
                return Outcome.UNREADABLE
            await self._mark_deleted(channel.id)
            return Outcome.DELETED  # settled at the end of the run
        except ChannelUnreadableError:
            log.warning("channel %s can't be checked now; nothing removed", channel.id)
            await self._checks(Checks.unreadable, channel.id)
            return Outcome.UNREADABLE
        except (RateLimitedError, StoreError, UnexpectedDataError) as exc:
            log.warning("the check of channel %s stopped for now: %s", channel.id, exc)
            return Outcome.FAILED
        finally:
            deleted = self.report.messages_deleted.get(channel.id, 0)
            if deleted:
                log.log(
                    logging.WARNING if deleted >= MANY_DELETED else logging.INFO,
                    "channel %s: %s messages were deleted on Discord, and are removed",
                    channel.id,
                    deleted,
                )
        if not understood:
            log.warning(
                "channel %s was compared to its end, but %s messages can't be understood",
                channel.id,
                self.report.messages_refused.get(channel.id, 0),
            )
            return Outcome.NOT_UNDERSTOOD
        return Outcome.FINISHED

    async def _compare(self, channel_id: int, state: CheckState, wanted: bool, named: bool) -> bool:
        """Returns False if too many messages were in a shape nobody understands, by the measure
        that stops the backfill: more than two on one page, or in a row."""
        row, understood = 0, True
        before = (await self._checks(Checks.begin, channel_id)).before_id
        edge = Edge(before)
        cursor = await self._store(Archive.cursor, channel_id)
        unreadable = state.unreadable_since is not None
        while True:
            stored = await self._checks(
                Checks.stored_versions, channel_id, before, limit=STORED_AT_ONCE
            )
            known = {*stored, *await self._checks(Checks.refused_below, channel_id, before)}
            # Nothing below was ever read. If there is something, the backfill brings it.
            if cursor.oldest is None:  # it hasn't been here, or the channel was empty then
                reached = not cursor.backfill_done
            else:
                reached = before is not None and before <= cursor.oldest
            if not known and (reached or not wanted):
                # What stands below the last entry was settled by the backfill, but can be gone.
                below = wanted and cursor.backfill_done
                if not (below and await self._checks(Checks.someone_below, channel_id, before)):
                    break
            # Off the list, what is newer than the newest known message isn't even asked for.
            at = before if wanted else max(known) + 1
            if at != edge.before:
                edge = Edge(at)
            page, read_at = await self._read_page(
                self.source.history_before, channel_id, at, stop_at_malformed=False
            )
            if at is not None and any(m.id >= at for m in page):  # it would never come to an end
                raise UnexpectedDataError("page", channel_id, "not older than asked for")
            if unreadable:
                await self._checks(Checks.unreadable, channel_id, False)
                unreadable = False
            lowest = min((m.id for m in page), default=0)
            if len(stored) == STORED_AT_ONCE:  # there may be more that wasn't read before asking
                lowest = max(lowest, min(stored))
            present = {m.id for m in page}
            read = replace(stretch([m for m in page if m.id >= lowest], edge, read_at), low=lowest)
            page = [m for m in page if m.id >= lowest and (wanted or m.id in stored)]
            if sum(isinstance(m, Malformed) for m in page) > MAX_MALFORMED:
                understood = False
            for one in page:
                row = row + 1 if isinstance(one, Malformed) else 0
                understood = understood and row <= MAX_MALFORMED
            await self._newer(channel_id, page, stored, read_at)
            missing = [mid for mid in known - present if mid >= lowest]
            for mid in await self._checks(Checks.could_be_deleted, missing, read_at):
                await self._missing(channel_id, mid, stored, wanted)
            edge = await self._checks(Checks.advance, channel_id, read)
            if lowest == 0:
                break
            before = lowest
        await self._checks(Checks.finish, channel_id, name_seen=named)
        return understood

    async def _newer(
        self,
        channel_id: int,
        page: Page,
        stored: dict[int, datetime | None],
        read_at: datetime,
    ) -> None:
        """Store what the archive lacks, and newer versions of what it has."""
        same = [
            m.id
            for m in page
            if isinstance(m, Message) and m.id in stored and m.edited_at == stored[m.id]
        ]
        refused, understood = await self._page(
            channel_id, [m for m in page if m.id not in same], read_at
        )
        if refused or understood or same:
            await self._store(
                Archive.note_refused, channel_id, refused, [*understood, *same], read_at
            )

    async def _missing(
        self,
        channel_id: int,
        message_id: int,
        stored: dict[int, datetime | None],
        wanted: bool,
    ) -> None:
        """The page doesn't have it. Only its own answer counts."""
        found, read_at = await self._one_message(channel_id, message_id)
        if found is not None:
            log.warning("a page of channel %s left out a message", channel_id)
            log.debug("that was message %s", message_id)
            self.report.holes += 1
            if wanted or message_id in stored:
                await self._newer(channel_id, [found], stored, read_at)
        elif await self._store(Archive.delete_message, message_id, channel_id):
            deleted = self.report.messages_deleted
            deleted[channel_id] = deleted.get(channel_id, 0) + 1

    async def _one_message(
        self, channel_id: int, message_id: int
    ) -> tuple[Message | Malformed | None, datetime]:
        """The message as it is now; None if it was certainly deleted. A blank one is certainly
        blank, as in :meth:`_read_page`."""
        read_at = await self._store(Archive.now)
        found = await self._ask_for(channel_id, message_id)
        if isinstance(found, Message) and found.is_blank:
            await self._need_content()
            found = await self._ask_for(channel_id, message_id)
            if isinstance(found, Message) and found.is_blank:
                await self._need_content()
        return found, read_at

    async def _ask_for(self, channel_id: int, message_id: int) -> Message | Malformed | None:
        """None only if Discord doesn't know the message, before and after it said that the history
        can be read. The permission could have been missing for the first answer alone."""
        found = await self._ask_once(channel_id, message_id)
        if found is None:
            if not await self._ask(self.source.can_read_history, channel_id):
                raise ChannelUnreadableError(channel_id)
            found = await self._ask_once(channel_id, message_id)
        return found

    async def _ask_once(self, channel_id: int, message_id: int) -> Message | Malformed | None:
        try:
            found = await self._ask(self.source.message, channel_id, message_id)
        except MessageGoneError as gone:
            if gone.message_id != message_id:
                raise UnexpectedDataError("answer", message_id, "about another message") from None
            return None
        if found.id != message_id:
            raise UnexpectedDataError("answer", message_id, "about another message")
        return found
