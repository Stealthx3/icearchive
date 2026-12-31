"""The check: compare everything stored with Discord, and remove what was deleted there.

A member can delete a message of any age while capture is stopped, and Discord keeps no list of
deletions. So every start owes each channel a check of its whole stored history, newest first
(``docs/design/live-engine.md``, section 1; what is owed: :mod:`icearchive.store.checks`).

**Nothing is removed because a page doesn't have it.** That is only a suspicion. Discord is asked
for that one message, and it is removed only if the answer is "unknown message" *and*, asked right
after, the channel's history can still be read. With any other answer nothing changes, the position
stays in front of that page, and the check stays owed.

**What is stored is read before Discord is asked,** so a message that is stored in between can't
look like a missing one.

**A message in a shape nobody understands is there.** It is never taken for deleted, and many of
them don't stop a check, as they stop the backfill: the older messages must still lose what was
deleted. Such a channel doesn't end as finished, though, but as not understood.

**Off the admin's list** a channel loses what was deleted and gets newer versions of what is
stored, but no message that the archive doesn't have.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Concatenate, ParamSpec, TypeVar

from icearchive.capture.channels import is_listed
from icearchive.capture.reader import MAX_MALFORMED, Outcome, Page, Reader
from icearchive.capture.source import (
    ChannelGoneError,
    ChannelUnreadableError,
    Malformed,
    MessageGoneError,
    RateLimitedError,
    SourceUnavailableError,
    UnexpectedDataError,
)
from icearchive.model import Channel, Message
from icearchive.store.archive import Archive, StoredChannel, StoreError
from icearchive.store.checks import Checks, CheckState

log = logging.getLogger(__name__)
P = ParamSpec("P")
T = TypeVar("T")

STORED_AT_ONCE = 1000  # IDs and edit times read from the store for one page
MANY_DELETED = 100  # in one channel and check: worth a loud warning


class Check(Reader):
    """One pass: every channel that is owed a check, or due for a routine one, once each. So one
    that can't be read never keeps the others waiting."""

    async def _run(self) -> None:
        # Whatever happened since the last run was missed. First of all, so a stop can't lose it.
        await self._checks(Checks.owe)
        await self._take_off_the_list()
        try:
            await self._need_content()
            listing = await self._ask(self.source.channels)
            self._note_nameless(listing)
            visible = {c.id: c for c in listing.channels}
            stored = {c.id: c for c in await self._store(Archive.stored_channels)}
            for state in await self._checks(Checks.due):
                channel = stored[state.channel_id]
                self.report.channels[channel.id] = await self._channel(
                    channel, state, visible.get(channel.id)
                )
        finally:  # writing a deletion down doesn't need Discord
            again, self._not_written = self._not_written, []
            for channel_id in again:
                await self._mark_deleted(channel_id, tries=1)
            await self._settle_outcomes()
            await self._name_refused()

    async def _checks(
        self, call: Callable[Concatenate[Checks, P], T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        return await self._store(lambda archive: call(Checks(archive), *args, **kwargs))

    async def _channel(
        self, channel: StoredChannel, state: CheckState, seen: Channel | None
    ) -> Outcome:
        if channel.is_thread and channel.parent_id in self._deleted:
            return Outcome.DELETED
        try:
            understood = await self._compare(channel, state, seen)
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
        except (RateLimitedError, SourceUnavailableError, StoreError, UnexpectedDataError) as exc:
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

    async def _compare(
        self, channel: StoredChannel, state: CheckState, seen: Channel | None
    ) -> bool:
        """Returns False if too many messages were in a shape nobody understands, by the measure
        that stops the backfill: more than two on one page, or in a row."""
        row, understood = 0, True
        before = (await self._checks(Checks.begin, channel.id)).before_id
        cursor = await self._store(Archive.cursor, channel.id)
        unreadable = state.unreadable_since is not None
        while True:
            stored = await self._checks(
                Checks.stored_versions, channel.id, before, limit=STORED_AT_ONCE
            )
            refused = (await self._store(Archive.refused_messages)).get(channel.id, ())
            known = {*stored, *(mid for mid in refused if before is None or mid < before)}
            reached = cursor.oldest is None or (before is not None and before <= cursor.oldest)
            if not known and reached and not cursor.backfill_done:
                break  # the backfill hasn't been further down
            page, read_at = await self._read_page(
                self.source.history_before, channel.id, before, stop_at_malformed=False
            )
            if unreadable:
                await self._checks(Checks.unreadable, channel.id, False)
                unreadable = False
            lowest = min((m.id for m in page), default=0)
            if len(stored) == STORED_AT_ONCE:  # there may be more that wasn't read before asking
                lowest = max(lowest, min(stored))
            page = [m for m in page if m.id >= lowest]
            if sum(isinstance(m, Malformed) for m in page) > MAX_MALFORMED:
                understood = False
            for one in page:
                row = row + 1 if isinstance(one, Malformed) else 0
                understood = understood and row <= MAX_MALFORMED
            await self._newer(channel, page, stored, read_at)
            for mid in sorted(known - {m.id for m in page}, reverse=True):
                if mid >= lowest:
                    await self._missing(channel, mid, stored)
            if lowest == 0:
                break
            before = lowest
            await self._checks(Checks.advance, channel.id, before)
        # After a restore the stored name may be an old one. Off the list none is taken over.
        name_seen = seen is not None and channel.listed
        if seen is not None and channel.listed:
            await self._store(
                Archive.save_channel,
                seen,
                None if is_listed(seen, frozenset(self.listed)) else False,
            )
        await self._checks(Checks.finish, channel.id, name_seen=name_seen)
        return understood

    async def _newer(
        self,
        channel: StoredChannel,
        page: Page,
        stored: dict[int, datetime | None],
        read_at: datetime,
    ) -> None:
        """Store what the archive lacks, and newer versions of what it has."""
        if not channel.listed:
            page = [m for m in page if m.id in stored]
        same = [
            m.id
            for m in page
            if isinstance(m, Message) and m.id in stored and m.edited_at == stored[m.id]
        ]
        refused, understood = await self._page(
            channel.id, [m for m in page if m.id not in stored], read_at
        )
        if refused or understood or same:
            await self._store(
                Archive.note_refused, channel.id, refused, [*understood, *same], read_at
            )

    async def _missing(
        self, channel: StoredChannel, message_id: int, stored: dict[int, datetime | None]
    ) -> None:
        """The page doesn't have it. Only its own answer counts."""
        found, read_at = await self._one_message(channel.id, message_id)
        if found is not None:
            log.warning("a page of channel %s left out message %s", channel.id, message_id)
            self.report.holes += 1
            await self._newer(channel, [found], stored, read_at)
        elif await self._store(Archive.delete_message, message_id, channel.id):
            deleted = self.report.messages_deleted
            deleted[channel.id] = deleted.get(channel.id, 0) + 1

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
        try:
            found = await self._ask(self.source.message, channel_id, message_id)
        except MessageGoneError as gone:
            if gone.message_id != message_id:
                raise UnexpectedDataError("answer", message_id, "about another message") from None
            if not await self._ask(self.source.can_read_history, channel_id):
                raise ChannelUnreadableError(channel_id) from None
            return None
        if found.id != message_id:
            raise UnexpectedDataError("answer", message_id, "about another message")
        return found
