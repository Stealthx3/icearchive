"""What is owed a comparison with Discord, per channel, and how far each has come.

* A **known gap** (a start, a lost connection, an event that couldn't be stored) makes a check
  *owed*. It stays owed, through any number of restarts, until a check that began after the gap is
  finished.
* A gap **during** a check doesn't restart it: with frequent gaps, old messages would never be
  reached. The check goes on, and one more is owed after it.
* After a **restore** every channel is hidden until its check is done (:meth:`Checks.restored`).
* A **routine** check follows no known gap. It is never owed, so nothing waits for it.

Every stored channel that isn't deleted takes part, also one that is off the admin's list: what is
stored from it must still lose what its members delete.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from icearchive.store.archive import Cause

if TYPE_CHECKING:
    from icearchive.store.archive import Archive

ROUTINE = timedelta(days=7)


@dataclass(frozen=True)
class CheckState:
    channel_id: int
    owed_since: datetime | None  # the oldest known gap not covered yet
    running: bool
    before_id: int | None  # a running check goes on below this ID; None: from the newest
    covered_until: datetime | None  # every deletion made before this was found
    unreadable_since: datetime | None


def _state(row: tuple[Any, ...]) -> CheckState:
    return CheckState(int(row[0]), row[1], bool(row[2]), row[3], row[4], row[5])


class Checks:
    """The checks of one store. Uses the archive's connection, locks and errors."""

    def __init__(self, archive: Archive) -> None:
        self._archive = archive

    def owe(self, channel_ids: Sequence[int] | None = None) -> int:
        """There was a gap: owe a check to these channels, or to every stored one. Call it before
        anything else is done about the gap. Returns how many channels that concerns.

        Without IDs, channels with nothing stored or refused are left out: they have nothing to
        compare, and catching up reads them anyway. A named channel always counts: perhaps it was
        its first message that couldn't be stored, and only the check brings that back.
        """
        with self._archive._write():
            return self._archive._owe(channel_ids)

    def unclear(
        self,
        channel_id: int | None,
        message_ids: Sequence[int],
        cause: Cause = Cause.NOT_UNDERSTOOD,
        more: bool = False,
    ) -> bool:
        """An event nobody understands, or one that couldn't be written: something changed. The
        messages it names aren't shown any more, stored or not, and :meth:`to_ask` names them. A
        deletion counts the same: removing is final, so Discord has to confirm it.

        ``channel_id``: None if the event didn't say. The store knows where its own messages are.
        ``more``: the event named others as well, but not usably. Then, and if it names none, or
        one that nobody can place, its channel owes a check; without a channel, every one does.

        Returns False if the store doesn't know the channel: then list the channels again."""
        a = self._archive
        ids = sorted(set(message_ids))
        with a._write():
            for mid in ids:
                a._lock_message(mid)
            placed: dict[int, list[int]] = {}
            for mid, where in a._execute(
                "SELECT message_id, channel_id FROM messages WHERE message_id = ANY(%s)", (ids,)
            ):
                placed.setdefault(int(where), []).append(int(mid))
            unplaced = sorted(set(ids) - {mid for found in placed.values() for mid in found})
            known = channel_id is not None and (
                a._execute("SELECT 1 FROM channels WHERE channel_id = %s", (channel_id,)).fetchone()
                is not None
            )
            if channel_id is not None and known and unplaced:
                placed.setdefault(channel_id, []).extend(unplaced)
            owed = {
                where
                for where, found in sorted(placed.items())
                if a._note_refused(where, found, (), None, cause=cause)
            }
            if channel_id is None and (more or unplaced or not ids):
                a._owe(None)
            else:
                if channel_id is not None and (more or not ids):
                    owed.add(channel_id)
                a._owe(sorted(owed))
        return channel_id is None or known

    def to_ask(self, limit: int = 20) -> list[tuple[int, int]]:
        """(channel, message) to ask Discord for, one by one, the longest waiting first. Only what
        waited long enough for Discord to know of it."""
        a = self._archive
        return [
            (int(r[0]), int(r[1]))
            for r in a._execute(
                "SELECT r.channel_id, r.message_id FROM refused_messages r"
                " JOIN channels c USING (channel_id)"
                " WHERE r.asked_at IS NULL AND r.refused_at < clock_timestamp() - %s"
                " AND c.deleted_at IS NULL ORDER BY r.refused_at, r.message_id LIMIT %s",
                (a.answers_lag, limit),
            )
        ]

    def asked(self, message_id: int, read_at: datetime) -> None:
        """Discord was asked for this message, and gave no usable answer. It stays hidden, and isn't
        asked for again before another event names it, or a check comes by."""
        a = self._archive
        with a._write():
            a._execute(
                "UPDATE refused_messages SET asked_at = now()"
                " WHERE message_id = %s AND refused_at < %s",
                (message_id, a._certain(read_at)),
            )

    def could_be_deleted(self, message_ids: Sequence[int], read_at: datetime) -> list[int]:
        """Which of these messages Discord must have known when it was asked at ``read_at``. One
        that was stored or refused only just before could be missing from the answer because it was
        too new, and removing it would be final."""
        a = self._archive
        return [
            int(r[0])
            for r in a._execute(
                "SELECT message_id FROM unnest(%s::bigint[]) AS t(message_id)"
                " LEFT JOIN messages m USING (message_id)"
                " LEFT JOIN refused_messages r USING (message_id)"
                " WHERE greatest(m.captured_at, r.refused_at) < %s"
                " ORDER BY message_id DESC",
                (list(message_ids), a._certain(read_at)),
            )
        ]

    def restored(self) -> None:
        """The archive was restored from a backup. Call it once the data is in place, before
        anything else. Every channel is hidden until a check that begins from now on is finished:
        the backup can hold what was deleted or replaced since. One that was being deleted in the
        backup owes no check; it stays hidden while its messages go.

        A check that was running in the backup starts again. Its position would skip the newest
        messages, and that is where the newest deletions are.

        What was deleted here on request is removed again at once: it is still on Discord, so no
        check would find it. So are the words of messages that their members edited while out."""
        a = self._archive
        paths: list[str] = []
        with a._write():
            for mid, reason in a._execute(
                "SELECT message_id, d.reason FROM rights.deleted_messages d"
                " JOIN messages USING (message_id) ORDER BY message_id"
            ).fetchall():
                a._lock_message(int(mid))
                paths += [
                    str(r[0])
                    for r in a._execute("SELECT * FROM redact_message(%s, %s)", (mid, reason))
                ]
            # And back: a stored message without words is a redacted one. The archive can be newer
            # than the rights backup.
            a._execute(
                "INSERT INTO rights.withheld SELECT message_id FROM messages m WHERE NOT EXISTS"
                " (SELECT 1 FROM message_revisions r WHERE r.message_id = m.message_id)"
                " ORDER BY message_id ON CONFLICT DO NOTHING"
            )
            paths += [
                str(r[0])
                for r in a._execute(
                    "SELECT redact_words(message_id) FROM rights.withheld"
                    " JOIN messages USING (message_id)"
                )
            ]
            a._execute("INSERT INTO restores VALUES (now()) ON CONFLICT DO NOTHING")
            # Names that were hidden after the backup was made. The stored one goes as well: it may
            # be older than the hidden one, and then that would look like a rename and be shown.
            # First, as in migration 0007, by the mark: for a row that was never counted.
            a._execute(
                "UPDATE channels c SET name_hidden = true, sealed_name = NULL, name_key_id = NULL"
                " WHERE c.kind = 'thread' AND c.name_hidings = 0"
                " AND is_withheld(c.channel_id) AND NOT EXISTS (SELECT 1"
                " FROM channels p WHERE p.channel_id = c.parent_id AND p.kind = 'forum')"
            )
            # Then by the count, with or without a mark. A row with the full count is from after,
            # and right: the thread may have been renamed since. This counts as a hiding, too, or a
            # second restore could find a row with the same count.
            a._execute(
                "UPDATE channels c SET name_hidden = true, name_hidings = c.name_hidings + 1"
                " FROM rights.hidden_names h WHERE h.thread_id = c.channel_id"
                " AND c.name_hidings < h.hidings"
            )
            # And back: the archive can be newer than the rights backup.
            a._execute(
                "INSERT INTO rights.hidden_names AS h"
                " SELECT channel_id, name_hidings, (now() AT TIME ZONE 'UTC')::date"
                " FROM channels WHERE name_hidings > 0 ORDER BY channel_id"
                " ON CONFLICT (thread_id) DO UPDATE SET hidings = EXCLUDED.hidings,"
                " hidden_on = greatest(h.hidden_on, EXCLUDED.hidden_on)"
                " WHERE h.hidings < EXCLUDED.hidings"
            )
            a._execute(
                "INSERT INTO capture_checks AS k (channel_id, owed_since, restored_at)"
                " SELECT channel_id, CASE WHEN deleted_at IS NULL THEN now() END, now()"
                " FROM channels ORDER BY channel_id"
                " ON CONFLICT (channel_id) DO UPDATE SET"
                " owed_since = CASE WHEN EXCLUDED.owed_since IS NOT NULL"
                " THEN coalesce(k.owed_since, EXCLUDED.owed_since) END,"
                " restored_at = EXCLUDED.restored_at, unreadable_since = NULL,"
                " owed_again = NULL, started_at = NULL, before_id = NULL, covered_until = NULL"
            )
        a.sweep(paths)

    def begin(self, channel_id: int) -> CheckState:
        """Start a check, or go on with the one that is running."""
        a = self._archive
        with a._write():
            a._execute(
                "INSERT INTO capture_checks AS k (channel_id, started_at) VALUES (%s, now())"
                " ON CONFLICT (channel_id) DO UPDATE"
                " SET started_at = coalesce(k.started_at, now())",
                (channel_id,),
            )
        return self.state(channel_id)

    def advance(self, channel_id: int, before_id: int) -> None:
        """Everything from ``before_id`` up was compared. It never moves up again."""
        a = self._archive
        with a._write():
            a._execute(
                "UPDATE capture_checks SET before_id = least(before_id, %s)"
                " WHERE channel_id = %s AND started_at IS NOT NULL",
                (before_id, channel_id),
            )

    def finish(self, channel_id: int, name_seen: bool) -> CheckState:
        """The running check reached the channel's first message. If there was another gap
        meanwhile, a check stays owed, since that gap. What a restore hid is shown again.

        ``name_seen``: whether the channel's current name was stored in this pass. After a restore
        the stored name of a thread may be an old one, and then it stays hidden until the thread
        is renamed."""
        a = self._archive
        with a._write():
            if not name_seen:
                a._execute(
                    "UPDATE channels c SET name_hidden = true FROM capture_checks k"
                    " WHERE c.channel_id = %s AND k.channel_id = c.channel_id"
                    " AND c.kind = 'thread' AND NOT c.name_hidden"
                    " AND k.started_at IS NOT NULL AND k.restored_at IS NOT NULL",
                    (channel_id,),
                )
            a._execute(
                "UPDATE capture_checks SET covered_until = started_at, owed_since = owed_again,"
                " owed_again = NULL, started_at = NULL, before_id = NULL, unreadable_since = NULL,"
                " restored_at = NULL"
                " WHERE channel_id = %s AND started_at IS NOT NULL",
                (channel_id,),
            )
        return self.state(channel_id)

    def unreadable(self, channel_id: int, now: bool = True) -> None:
        """Note that a channel can't be read (or can again). What is owed stays owed."""
        a = self._archive
        with a._write():
            a._execute(
                "INSERT INTO capture_checks AS k (channel_id, unreadable_since)"
                " VALUES (%s, CASE WHEN %s THEN now() END) ON CONFLICT (channel_id) DO UPDATE"
                " SET unreadable_since = CASE WHEN %s"
                " THEN coalesce(k.unreadable_since, now()) END",
                (channel_id, now, now),
            )

    def state(self, channel_id: int) -> CheckState:
        rows = self._archive._execute(
            "SELECT channel_id, owed_since, started_at IS NOT NULL, before_id, covered_until,"
            " unreadable_since FROM capture_checks WHERE channel_id = %s",
            (channel_id,),
        ).fetchall()
        return _state(rows[0]) if rows else CheckState(channel_id, None, False, None, None, None)

    def due(self, routine: timedelta = ROUTINE) -> list[CheckState]:
        """What to compare, most important first: owed checks, the ones already running before
        the others, then by how long they have been owed; then routine checks, running or due."""
        return [
            _state(r)
            for r in self._archive._execute(
                "SELECT c.channel_id, k.owed_since, k.started_at IS NOT NULL, k.before_id,"
                " k.covered_until, k.unreadable_since"
                " FROM channels c LEFT JOIN capture_checks k USING (channel_id)"
                " WHERE c.deleted_at IS NULL"
                " AND (k.owed_since IS NOT NULL OR k.started_at IS NOT NULL"
                " OR (coalesce(k.covered_until, '-infinity') < now() - %s"
                " AND (EXISTS (SELECT 1 FROM messages m WHERE m.channel_id = c.channel_id)"
                " OR EXISTS (SELECT 1 FROM refused_messages r"
                " WHERE r.channel_id = c.channel_id))))"
                " ORDER BY k.owed_since IS NULL, k.started_at IS NULL, k.owed_since,"
                " k.covered_until NULLS FIRST, c.channel_id",
                (routine,),
            )
        ]

    def refused_below(self, channel_id: int, before_id: int | None) -> list[int]:
        """Refused messages of this channel below ``before_id``, stored or not."""
        return [
            int(r[0])
            for r in self._archive._execute(
                "SELECT message_id FROM refused_messages WHERE channel_id = %s"
                " AND (%s::bigint IS NULL OR message_id < %s::bigint) ORDER BY message_id",
                (channel_id, before_id, before_id),
            )
        ]

    def stored_versions(
        self, channel_id: int, before_id: int | None, limit: int = 1000
    ) -> dict[int, datetime | None]:
        """Stored messages below ``before_id``, newest first, with their edit times. Read them
        **before** asking Discord for the same stretch: what is stored in between then can't look
        like a message that is missing there."""
        return {
            int(r[0]): r[1]
            for r in self._archive._execute(
                "SELECT message_id, edited_at FROM messages WHERE channel_id = %s"
                " AND (%s::bigint IS NULL OR message_id < %s::bigint)"
                " ORDER BY message_id DESC LIMIT %s",
                (channel_id, before_id, before_id, limit),
            )
        }
