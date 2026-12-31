"""Backfill: read each chosen channel's history into the store, and resume after a stop.

One run does this, for one server:

1. finish channel deletions that were interrupted, each on its own, and take channels off the list
   that the admin took off, before Discord is asked for anything;
2. list the channels, store the chosen ones (:mod:`icearchive.capture.channels`), and take channels
   that are no longer on the admin's list off it;
3. ask about every stored channel the source no longer lists: it may have been deleted while capture
   was stopped, or before an earlier run could write that down;
4. for each chosen channel: catch up with what is newer than the newest message seen, go on
   backwards from the oldest, and fetch files that are still missing.

**A stop at any point loses nothing.** The cursor moves only after a page is stored, and storing a
message again changes nothing, so the next run repeats at most one page.

**An empty page ends a channel only if the history could be read.** Discord also sends empty pages
when the permission is missing, so the engine asks for the permission, and then for the page again:
the permission may have come back just after the first answer.

**A blank message is stored only if its member certainly left it blank.** Discord sends every
message blank when the bot lacks the message content intent, and the owner can switch that off while
a run reads. So a page with a blank message counts only if the intent was there before *and* after
it was read. If it is missing, the run ends, and the cursor stays in front of the page.

**One message in an unexpected shape doesn't stop a channel.** It is counted and passed, and its ID
is stored in the step that moves the cursor; every report names it until it was read properly. With
three on one page, or in a row across pages and channels, Discord's format has rather changed: the
channel stops in front of that page, and the next channel goes on.

**Only a certain deletion removes anything:** gone from its own history *and* missing from a fresh
list of channels. If it can't be written down, the other channels go on, it is tried once more at
the end, and the report names it. The next run finds it again in step 1 or 3.

Not done here: edits and deletions of messages already read that happened while capture was stopped.
The live engine finds those.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from contextlib import suppress
from datetime import datetime, timedelta

from icearchive.capture.channels import is_listed, select
from icearchive.capture.reader import (
    CLOCKS_APART,
    ClocksDisagreeError,
    NoContentError,
    Outcome,
    Reader,
    Report,
    TooManyMalformedError,
    _said,
)
from icearchive.capture.source import (
    ChannelGoneError,
    ChannelUnreadableError,
    RateLimitedError,
    SourceError,
    SourceUnavailableError,
    UnexpectedDataError,
)
from icearchive.model import Channel
from icearchive.store.archive import (
    Archive,
    ChannelSaved,
    Gap,
    Listing,
    StoredChannel,
    StoreError,
    snowflake_at,
)

log = logging.getLogger(__name__)


class Backfill(Reader):
    """Reads what the archive doesn't have yet. See the module's description."""

    async def run(self) -> Report:
        """Always returns the report, which says how far it came and why it ended early."""
        try:
            await self._run()
        except Exception as exc:
            self.report.ended_early = _said(exc)
            log.error("the backfill ended early: %s", self.report.ended_early)
        finally:
            self.report.deletions_not_written = tuple(self._not_written)
            if self._archive is not None:
                self._archive.forget_cached_keys()
                with suppress(StoreError):  # so the next run needn't wait for the server to notice
                    self._archive.release_reading()
                self._archive.conn.close()
        return self.report

    async def _run(self) -> None:
        for channel_id in await self._store(Archive.unfinished_deletions):
            await self._mark_deleted(channel_id)
        # Before Discord is asked, so it counts even if Discord is out.
        for channel in await self._try_to_store("unlisting", Archive.stored_channels) or ():
            if channel.listed and not is_listed(channel, frozenset(self.listed)):
                await self._try_to_store(f"unlisting {channel.id}", Archive.unlist, channel.id)
        failed: Exception | None = None
        try:
            await self._read()
        except Exception as exc:
            failed = exc  # Discord may be out, but writing a deletion down doesn't need it
        again, self._not_written = self._not_written, []
        for channel_id in again:
            await self._mark_deleted(channel_id, tries=1)
        await self._settle_outcomes()
        self.report.passed_over = await self._try_to_store("gaps", Archive.gaps) or []
        self.report.messages_not_stored = (
            await self._try_to_store("refused messages", Archive.refused_messages) or {}
        )
        self.report.messages_outdated = (
            await self._try_to_store("outdated messages", Archive.outdated_messages) or {}
        )
        if failed is not None:
            raise failed

    async def _read(self) -> None:
        report = self.report
        await self._need_content()
        guild = await self._ask(self.source.guild)
        await self._try_to_store("server name", Archive.ensure_guild, guild.id, guild.name)
        listing = await self._ask(self.source.channels)
        # Before anything is saved: a wrong time, once stored, would let in what was posted while a
        # channel was off the list.
        if abs(listing.at - self._host_time()) > CLOCKS_APART:
            raise ClocksDisagreeError
        self._note_nameless(listing)
        visible = {c.id: c for c in listing.channels}
        picked = select(visible.values(), self.listed)
        malformed = {m.id for m in listing.malformed}
        report.channels_malformed = tuple(sorted(malformed))
        for odd in listing.malformed:
            log.warning("channel %s can't be understood: %s", odd.id, odd.problem)
            if odd.id in self.listed:
                report.channels[odd.id] = Outcome.FAILED
        # Their threads can't be judged or stored without them, but Discord shows those too.
        for thread in visible.values():
            if (
                thread.is_thread
                and thread.parent_id in malformed
                and is_listed(thread, frozenset(self.listed))
            ):
                report.channels[thread.id] = Outcome.FAILED
        report.missing = tuple(i for i in picked.missing if i not in report.channels)

        chosen = {c.id for c in picked.chosen}
        stored = await self._try_to_store("deleted channels", Archive.stored_channels)
        for channel in stored or ():
            if channel.id in chosen or (channel.is_thread and channel.parent_id in self._deleted):
                continue
            if channel.id in malformed:
                continue  # it is there
            if channel.id not in visible:
                await self._look_for_deleted(channel)
            elif not is_listed(visible[channel.id], frozenset(self.listed)):
                # (A listed thread whose own channel can't be seen isn't chosen, but stays listed.)
                await self._try_to_store(
                    f"unlisting {channel.id}", Archive.save_channel, visible[channel.id], False
                )
        for parent in picked.parents:
            await self._try_to_store(f"channel {parent.id}", Archive.save_channel, parent, False)
        # All of them first: reading can take hours, and a stop meanwhile must not make the gap of a
        # channel longer that was put back in this run too.
        for channel_now in picked.chosen:
            problem = await self._save(channel_now, listing.at)
            if problem is not None:
                report.channels[channel_now.id] = problem
        for channel_now in picked.chosen:
            if channel_now.id not in report.channels:
                report.channels[channel_now.id] = await self._channel(channel_now)
        await self._asked_for(picked.chosen)
        # A thread's name waits until something of its starter's is stored; it may be now.
        for thread in picked.chosen:
            if thread.is_thread and report.channels[thread.id] is Outcome.FINISHED:
                await self._try_to_store(
                    f"name of thread {thread.id}", Archive.save_channel, thread, True
                )
        report.files_missing = await self._try_to_store("file counts", Archive.file_counts) or {}

    async def _settle_outcomes(self) -> None:
        """Say of a deleted channel what is true now, at the end of the run."""
        found = {
            c: o
            for c, o in self.report.channels.items()
            if o in (Outcome.DELETED, Outcome.DELETION_BEGUN, Outcome.DELETION_NOT_WRITTEN)
        }
        if not found:
            return
        unknown = await self._try_to_store("deletion states", Archive.open_channels)
        begun = await self._try_to_store("deletion states", Archive.unfinished_deletions)
        for channel_id in found:
            if unknown is None or begun is None or channel_id in unknown:
                self.report.channels[channel_id] = Outcome.DELETION_NOT_WRITTEN
            elif channel_id in begun:
                self.report.channels[channel_id] = Outcome.DELETION_BEGUN
            else:
                self.report.channels[channel_id] = Outcome.DELETED

    # ---------- one channel ----------

    async def _save(self, channel: Channel, seen_at: datetime) -> Outcome | None:
        """Record that the channel is listed. Returns why it can't be read, or None if it can."""
        if channel.is_thread and channel.parent_id in self._not_saved:
            return Outcome.FAILED  # whether it was off the list meanwhile couldn't be noted
        listing = Listing(seen_at, itself=channel.id in self.listed)
        try:
            saved = await self._store(Archive.save_channel, channel, True, listing)
        except StoreError as exc:
            log.warning("channel %s can't be saved: %s", channel.id, exc)
            self._not_saved.add(channel.id)
            return Outcome.FAILED
        if saved is ChannelSaved.STORED:
            return None
        if saved is ChannelSaved.DELETED:
            return Outcome.DELETED
        self._not_saved.add(channel.id)
        if saved is ChannelSaved.TIME_NOT_LATER:
            self.report.steps_skipped.append(
                f"putting channel {channel.id} back: Discord's time isn't later than when it was"
                " last seen listed"
            )
        return Outcome.FAILED  # or storing the thread's channel failed, just before

    async def _channel(self, channel: Channel) -> Outcome:
        if channel.is_thread and channel.parent_id in self._deleted:
            return Outcome.DELETED
        try:
            await self._catch_up(channel.id)
            await self._go_back(channel.id)
            await self._catch_up(channel.id)  # posted meanwhile
            await self._missing_files(channel.id)
        except ChannelGoneError as gone:
            if not await self._certainly_deleted(channel.id, gone):
                return Outcome.UNREADABLE
            await self._mark_deleted(channel.id)
            return Outcome.DELETED  # settled at the end of the run
        except ChannelUnreadableError:
            log.warning("channel %s can't be read; nothing removed", channel.id)
            return Outcome.UNREADABLE
        except (
            RateLimitedError,
            SourceUnavailableError,
            StoreError,
            UnexpectedDataError,
            TooManyMalformedError,
        ) as exc:
            log.warning("channel %s stopped for now: %s", channel.id, exc)
            return Outcome.FAILED
        return Outcome.FINISHED

    async def _go_back(self, channel_id: int) -> None:
        """From the oldest message seen to the channel's first."""
        cursor = await self._store(Archive.cursor, channel_id)
        while not cursor.backfill_done:
            page, read_at = await self._read_page(
                self.source.history_before, channel_id, cursor.oldest
            )
            if not page:
                await self._store(Archive.advance_cursor, channel_id, None, None, True)
                return
            refused, understood = await self._page(channel_id, page, read_at)
            ids = [m.id for m in page]
            # The first page also says where catching up starts.
            newest = max(ids) if cursor.oldest is None else None
            cursor = await self._store(
                Archive.advance_cursor,
                channel_id,
                min(ids),
                newest,
                False,
                refused,
                understood,
                read_at,
            )

    async def _catch_up(self, channel_id: int) -> None:
        """From the newest message seen to the channel's last. Before the first page there is
        nothing to catch up with; a channel that was finished while empty is read from its start."""
        cursor = await self._store(Archive.cursor, channel_id)
        if cursor.newest is None and not cursor.backfill_done:
            return
        after = cursor.newest or 0
        while True:
            page, read_at = await self._read_page(self.source.history_after, channel_id, after)
            if not page:
                return
            refused, understood = await self._page(channel_id, page, read_at)
            after = max(m.id for m in page)
            await self._store(
                Archive.advance_cursor, channel_id, None, after, False, refused, understood, read_at
            )

    # ---------- gaps the operator asked for ----------

    async def _asked_for(self, chosen: Sequence[Channel]) -> None:
        """Read what was passed over, where the operator wants it. The cursors have nothing to do
        with it. A gap goes only when its channel and every thread it covers were read through: the
        ones known to be public, because a private thread is captured only by its own ID."""
        gaps = [
            g for g in await self._try_to_store("gaps asked for", Archive.gaps) or () if g.asked
        ]
        if not gaps:
            return
        stored = await self._try_to_store("gaps asked for", Archive.stored_channels) or []
        for gap in gaps:
            covered = {gap.channel_id} | {
                c.id
                for c in stored
                if c.is_thread and c.parent_id == gap.channel_id and c.private is False
            }
            readable = {c.id for c in chosen if self.report.channels.get(c.id) is Outcome.FINISHED}
            done = [await self._read_gap(c, gap) for c in sorted(covered & readable)]
            if covered <= readable and all(done):
                await self._try_to_store("a gap asked for", Archive.gap_was_read, gap)

    async def _read_gap(self, channel_id: int, gap: Gap) -> bool:
        # The gap's last millisecond belongs to it.
        after, last = snowflake_at(gap.start), snowflake_at(gap.end + timedelta(milliseconds=1))
        try:
            while True:
                page, read_at = await self._read_page(self.source.history_after, channel_id, after)
                inside = [m for m in page if m.id <= last]
                refused, understood = await self._page(channel_id, inside, read_at)
                await self._store(Archive.note_refused, channel_id, refused, understood, read_at)
                if len(inside) < len(page) or not page:
                    return True
                after = max(m.id for m in page)
        except NoContentError:
            raise
        except (SourceError, StoreError) as exc:
            log.warning("a gap in channel %s wasn't read: %s", channel_id, exc)
            return False

    # ---------- deletions ----------

    async def _look_for_deleted(self, channel: StoredChannel) -> None:
        """The source doesn't list a stored channel. Remove it only if that means deleted; if not,
        see that it is off the list when the admin took it off."""
        try:
            await self._ask(self.source.history_before, channel.id, None, 1)
        except ChannelGoneError as gone:
            if await self._certainly_deleted(channel.id, gone):
                await self._mark_deleted(channel.id)
                return
        except (
            ChannelUnreadableError,
            RateLimitedError,
            SourceUnavailableError,
            UnexpectedDataError,
        ):
            log.warning("stored channel %s isn't listed any more; nothing removed", channel.id)
        if channel.listed and not is_listed(channel, frozenset(self.listed)):
            await self._try_to_store(f"unlisting {channel.id}", Archive.unlist, channel.id)
