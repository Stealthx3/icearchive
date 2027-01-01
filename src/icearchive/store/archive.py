"""Writing captured messages into the raw store, members' rights first.

Every write goes through :class:`Archive`:

* **Exclusions first, checked under a lock.** Each write locks the member (shared) inside its
  transaction and checks there whether they left; leaving takes the lock exclusively. A write that
  starts after that stores nothing of that member, only a placeholder: somebody wrote something
  here (migration 0012).
* **A removed message stays removed.** Each message is locked by ID while it is stored or deleted. A
  deletion that arrives before its message is stored leaves a content-free early marker, and a
  database trigger refuses to store a message with a redaction record or an early marker.
* **An edit is stored like a message.**
* **Everything a member wrote is sealed** with that member's data key before it reaches the database
  or the blob volume. The data key is kept only wrapped by the key-encryption key (KEK).
* **Files follow their rows.** Files whose rows are dropped are queued for deletion in the same
  transaction and swept after the commit; files left by a failed write or a crash are swept as
  orphans once they are older than a grace period. A write can't outlast that period
  (``TRANSACTION_TIMEOUT``).
* **Lock order is member, message, rows**, and rows of several messages in ascending ID order.
* **No start without the rights schema.** The pepper and the KEK are checked against stored check
  values, so a changed pepper can't silently empty the exclusion lists.

Defaults where the owner hasn't decided yet are the most protective ones (:class:`CapturePolicy`).

The caller owns the connection. :class:`Archive` switches it to autocommit, so each public method is
exactly one transaction and its locks end with it. Errors from the database are re-raised as
:class:`StoreError` with only the SQLSTATE, so no IDs or values reach logs.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from itertools import takewhile
from typing import TYPE_CHECKING, Any, LiteralString, cast

import psycopg

from icearchive import crypto
from icearchive.model import SAID, Attachment, Author, Channel, Message
from icearchive.policy import CapturePolicy
from icearchive.store.blobs import BlobStore

if TYPE_CHECKING:
    from icearchive.config import CryptoSettings

DISCORD_EPOCH_MS = 1_420_070_400_000
_MEMBER_LOCK = 0x1CEA_0001
_READER_LOCK = 0x1CEA_0003  # 0x1CEA_0002 is a message's, in SQL (lock_message)
_MENTIONS_LOCK = 0x1CEA_0005  # 0x1CEA_0004 is lock_places()
LOCK_TIMEOUT = "10s"  # waiting for another writer
TRANSACTION_TIMEOUT = "5min"  # a whole write; must stay well below ORPHAN_GRACE
ORPHAN_GRACE = timedelta(hours=1)
EARLY_KEPT = timedelta(hours=24)  # far longer than a history page or an event can be on its way
# Asked right after an event, Discord may still answer with the state before it. An assumption,
# until the test server says how long.
ANSWERS_LAG = timedelta(seconds=5)
MANY_QUESTIONS = 20  # more messages of one channel to ask for one by one: check it instead
_BATCH = 500  # messages removed per transaction; each costs a lock
_RETRYABLE = {"55P03", "40P01", "40001"}  # lock timeout, deadlock, conflict
_PEPPER_CHECK = b"icearchive:pepper-check:v1"
_RESTORE_RIGHTS = "restore the newest rights backup (the `rights` schema) before capture"
_USER_MENTION = re.compile(r"<@!?(\d{15,21})>")
_KEPT_MENTION = re.compile(r"<@~([0-9a-f]{32})>")
SOMEONE = "someone"  # what is left of a mention of somebody who left: "<@someone>" in a text


class StoreError(Exception):
    """A database error, reported by SQLSTATE only."""

    def __init__(
        self,
        text: str,
        sqlstate: str | None = None,
        retryable: bool = False,
        refused: bool = False,
    ) -> None:
        super().__init__(text)
        self.sqlstate = sqlstate
        self.retryable = retryable  # nothing was written; the same call may work now, as it is
        self.refused = refused  # these values can never be stored; others can

    @classmethod
    def of(cls, exc: psycopg.Error) -> StoreError:
        # 08: connection errors. 57P: the server is stopping, starting, or ended this session.
        # Without an SQLSTATE the error is the client's own: about the connection, or about values
        # it won't even send (a NUL character, for example).
        state = exc.sqlstate
        if state is None:
            if isinstance(exc, psycopg.OperationalError | psycopg.InterfaceError):
                return ConnectionLostError("database connection lost")
            return cls("the database client refused the values", refused=True)
        if state.startswith(("08", "57P")):
            return ConnectionLostError("database connection lost", state)
        return cls(
            f"database error {state}",
            state,
            retryable=state in _RETRYABLE,
            refused=state.startswith(("22", "23")),  # data that doesn't fit, or breaks a rule
        )


class ConnectionLostError(StoreError):
    """No connection to the database, or not any more. Try again on a new one."""


class CommitUnknownError(StoreError):
    """The connection failed while committing: the write may or may not have happened.

    Call the method again, on a new connection: none of them does harm when repeated.
    """


class Cause(Enum):
    """Why a message was refused, for the operator (migration 0012)."""

    NOT_UNDERSTOOD = "not_understood"
    DROPPED = "dropped"
    NOT_WRITTEN = "not_written"


class ChannelNotStoredError(StoreError):
    """The message's channel has no row yet: save the channel, then try again. Not a deletion."""


class AlreadyReadingError(StoreError):
    """Another process is reading into this store. Two at once could leave a gap for good."""


class SweepRefusedError(StoreError):
    """Sweeping would delete every file there is; the database is probably the wrong one."""


class RightsNotReadyError(StoreError):
    """The rights schema has no check values, or the pepper or KEK doesn't match them."""


@dataclass(frozen=True)
class Keyring:
    """The KEK and the pepper, read from their secret files. Never logged or printed."""

    kek_id: str
    kek: bytes = field(repr=False)
    pepper: bytes = field(repr=False)

    @classmethod
    def from_settings(cls, settings: CryptoSettings) -> Keyring:
        kek = bytes.fromhex(settings.kek_file.read_text())
        if len(kek) != crypto.KEY_BYTES:
            raise crypto.CryptoError("the key-encryption key must be 32 bytes (64 hex characters)")
        return cls(settings.kek_id, kek, settings.pepper_file.read_bytes())

    def author_hash(self, author_id: int) -> bytes:
        return crypto.author_hash(self.pepper, author_id)

    def mention(self, author_id: int) -> str:
        """A keyed pseudonym for a mentioned member, unlike the hash in ``rights.leavers``. Without
        the pepper nobody can tell that the two belong together."""
        return self.mention_of(self.author_hash(author_id))

    def mention_of(self, author_hash: bytes) -> str:
        return hmac.new(self.pepper, b"mention:" + author_hash, hashlib.sha256).hexdigest()[:32]

    def pepper_check(self) -> bytes:
        return hmac.new(self.pepper, _PEPPER_CHECK, hashlib.sha256).digest()


def snowflake_at(when: datetime) -> int:
    """The highest ID from before that moment."""
    return ((int(when.timestamp() * 1000) - DISCORD_EPOCH_MS) << 22) - 1


def snowflake_time(snowflake: int) -> datetime:
    """When a Discord ID was made (the message's creation time)."""
    return datetime.fromtimestamp(((snowflake >> 22) + DISCORD_EPOCH_MS) / 1000, tz=UTC)


def _cutoff(*retention_days: int | None) -> datetime | None:
    """The time before which nothing is kept, by the shortest of the limits that are set."""
    days = [int(d) for d in retention_days if d is not None]
    return datetime.now(UTC) - timedelta(days=min(days)) if days else None


def _json(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str).encode("utf-8")


class ChannelSaved(Enum):
    """What :meth:`Archive.save_channel` did."""

    STORED = "stored"
    DELETED = "deleted"  # the channel, or the thread's channel, was deleted: drop it for good
    PARENT_NOT_STORED = "parent not stored"  # save the thread's channel first, then try again
    TIME_NOT_LATER = "time not later"  # not put back: what was missed can't be told by these times


class FileProblem(Enum):
    """Why a file isn't stored."""

    DELETED = "deleted"  # certainly; never asked for again
    TOO_LARGE = "too_large"  # asked for again once the cap is raised
    UNAVAILABLE = "unavailable"
    WRONG_SIZE = "wrong_size"
    NOT_STORED = "not_stored"  # fetched, but the file volume or the database refused it


# How long to wait after the first, second … failed try; after the last, only when asked to.
FILE_WAITS = (timedelta(hours=1), timedelta(days=1), timedelta(days=7), timedelta(days=30))


@dataclass(frozen=True)
class StoredChannel:
    id: int
    parent_id: int | None
    is_thread: bool
    listed: bool
    itself: bool  # listed by its own ID
    private: bool | None  # threads; None: not known


@dataclass(frozen=True)
class Listing:
    """A run saw the channel on the admin's list."""

    at: datetime  # Discord's time of the list of channels, to the second, rounded down
    itself: bool  # by its own ID, not only through its channel


@dataclass(frozen=True)
class Gap:
    """What was posted in a channel and its threads in this stretch of Discord's time isn't read."""

    channel_id: int
    start: datetime
    end: datetime
    asked: bool = False  # the operator wants it read after all; it isn't yet


@dataclass(frozen=True)
class Edge:
    """How far reading backwards has come: everything from ``before`` up was read."""

    before: int | None = None  # None: nothing yet
    someone: bool = False  # somebody who left wrote between there and the next entry above
    unsure: bool = True  # perhaps somebody did. Nobody knows before an entry above was read
    # The next entry from ``before`` up, and the next one that somebody said. An entry goes only
    # when its author leaves, and what Discord wrote ("joined the server") leaves no placeholder.
    above: int | None = None
    said: int | None = None
    # No placeholder is taken away after this entry in this reading: it could belong above.
    keep: int | None = None


@dataclass(frozen=True)
class Stretch:
    """What was read from Discord in one go: all there is between two places of a channel."""

    messages: Sequence[Message] = ()
    unclear: Sequence[int] = ()  # IDs of messages nobody understands: perhaps of somebody who left
    edge: Edge = Edge()  # where it was read from, backwards
    low: int = 0  # the lowest ID read; 0: the channel's beginning was reached
    read_at: datetime | None = None
    first_time: bool = False  # what lies below was never read


@dataclass(frozen=True)
class Cursor:
    """How far a channel's capture has come. IDs of messages seen, not necessarily stored; never of
    somebody who left."""

    oldest: int | None = None  # the backfill continues before this one
    newest: int | None = None  # catching up after a gap starts after this one
    backfill_done: bool = False
    edge: Edge = field(default=Edge(), compare=False)  # where the run that reads goes on


def pseudonymize_text(keyring: Keyring, text: str) -> str:
    """Replace each user mention in ``text`` with the member's keyed pseudonym."""
    return _USER_MENTION.sub(lambda m: f"<@~{keyring.mention(int(m.group(1)))}>", text)


def pseudonymize(keyring: Keyring, payload: dict[str, Any]) -> dict[str, Any]:
    """Replace user mentions with keyed pseudonyms: in the text, in every string of the embeds, and
    in the mention list.

    Called once, on entry to :meth:`Archive.save_message`, so nothing is ever sealed with a member's
    ID in it.
    """

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            return pseudonymize_text(keyring, value)
        if isinstance(value, dict):
            return {clean(k): clean(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [clean(v) for v in value]
        return value

    mentions = [keyring.mention(int(i)) for i in payload.get("mentions", [])]
    return {**{k: clean(v) for k, v in payload.items()}, "mentions": mentions}


def _forget(text: str, leavers: dict[str, datetime | None], when: datetime) -> str:
    """Replace the pseudonyms of people who left, in a sealed text written at ``when``. Of those who
    came back, only what is older than that. The pseudonyms are 32 hex digits of a keyed hash, so
    nothing else can look like one."""
    for pseudonym, back in leavers.items():
        if pseudonym in text and (back is None or when <= back):
            text = text.replace(f"<@~{pseudonym}>", f"<@{SOMEONE}>").replace(pseudonym, SOMEONE)
    return text


# Every sealed text that can hold a mention: how to read on after a place, in order; how to replace
# one; and what it is bound to.
_SEALED_TEXTS: tuple[tuple[LiteralString, LiteralString, str], ...] = (
    (
        "SELECT r.message_id, r.revision, m.created_at, k.key_id::text, k.wrapped_key, r.sealed"
        " FROM message_revisions r JOIN messages m USING (message_id)"
        " JOIN keystore.author_keys k USING (key_id) WHERE (r.message_id, r.revision) > (%s, %s)"
        " ORDER BY r.message_id, r.revision LIMIT %s FOR UPDATE OF r",
        "UPDATE message_revisions SET sealed = %s WHERE message_id = %s AND revision = %s",
        "message:{0}:{1}",
    ),
    (
        "SELECT a.attachment_id, 0, m.created_at, k.key_id::text, k.wrapped_key, a.sealed_meta"
        " FROM attachments a JOIN messages m USING (message_id)"
        " JOIN keystore.author_keys k USING (key_id) WHERE (a.attachment_id, 0) > (%s, %s)"
        " ORDER BY a.attachment_id LIMIT %s FOR UPDATE OF a",
        "UPDATE attachments SET sealed_meta = %s WHERE attachment_id = %s AND %s = 0",
        "attachment:{0}:meta",
    ),
    (
        "SELECT c.channel_id, 0, to_timestamp(((c.channel_id >> 22) + 1420070400000) / 1000.0),"
        " k.key_id::text, k.wrapped_key, c.sealed_name"
        " FROM channels c JOIN keystore.author_keys k ON k.key_id = c.name_key_id"
        " WHERE (c.channel_id, 0) > (%s, %s) ORDER BY c.channel_id LIMIT %s FOR UPDATE OF c",
        "UPDATE channels SET sealed_name = %s WHERE channel_id = %s AND %s = 0",
        "channel:{0}:name",
    ),
)


def _int32(value: int) -> int:
    v = (value ^ (value >> 32)) & 0xFFFFFFFF
    return v - (1 << 32) if v >= 1 << 31 else v


def _ad_time(when: datetime) -> str:
    """A time as bound into associated data: UTC, microseconds, whatever the session's zone."""
    return when.astimezone(UTC).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class MemberState:
    erased: bool
    out: bool  # they left, for good or not
    messages: int
    first: date | None  # the days (UTC) of the first and last stored message
    last: date | None
    files: int


class Archive:
    answers_lag = ANSWERS_LAG

    def __init__(
        self,
        conn: psycopg.Connection[tuple[Any, ...]],
        keyring: Keyring,
        blobs: BlobStore,
        policy: CapturePolicy | None = None,
    ):
        from psycopg.pq import TransactionStatus

        if conn.info.transaction_status != TransactionStatus.IDLE:
            raise RuntimeError("give Archive a connection with no transaction open")
        conn.autocommit = True
        self.conn = conn
        self.keyring = keyring
        self.blobs = blobs
        self.policy = policy or CapturePolicy()
        self._keys: dict[int, tuple[str, bytes]] = {}  # author_id → (key_id, data key), committed
        self._txn_keys: dict[int, tuple[str, bytes]] = {}  # made in the open transaction
        self._destroyed_seen: int | None = None
        self._commit_sent = False
        self.check_rights()
        self._execute(
            "SELECT set_config('lock_timeout', %s, false),"
            " set_config('transaction_timeout', %s, false)",
            (LOCK_TIMEOUT, TRANSACTION_TIMEOUT),
        )

    # ---------- setup checks ----------

    @staticmethod
    def initialize_rights(conn: psycopg.Connection[tuple[Any, ...]], keyring: Keyring) -> bool:
        """Record the pepper's and the KEK's check values once (``icearchive rights init``).

        Returns True if it recorded them now, False if they were there and match. Refuses when the
        check values are missing but the store isn't new: the list of who left holds entries, or the
        archive holds data (restored without its rights backup). Starting then would capture erased
        and opted-out members again.
        """
        try:
            return Archive._initialize_rights(conn, keyring)
        except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName):
            raise RightsNotReadyError(f"the rights schema is missing; {_RESTORE_RIGHTS}") from None
        except psycopg.Error as exc:
            raise StoreError.of(exc) from None

    @staticmethod
    def _initialize_rights(conn: psycopg.Connection[tuple[Any, ...]], keyring: Keyring) -> bool:
        with conn.transaction():
            rows = {
                str(r[0]): bytes(r[1])
                for r in conn.execute("SELECT name, value FROM rights.key_checks").fetchall()
            }
            if rows:
                Archive._verify(rows, keyring)
                return False
            listed = conn.execute("SELECT count(*) FROM rights.leavers").fetchone()
            if listed and listed[0]:
                raise RightsNotReadyError(
                    f"exclusion lists exist without check values; {_RESTORE_RIGHTS}"
                )
            used = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM authors) OR EXISTS (SELECT 1 FROM messages)"
                " OR EXISTS (SELECT 1 FROM redactions) OR EXISTS (SELECT 1 FROM someone_wrote)"
            ).fetchone()
            if used and used[0]:
                raise RightsNotReadyError(
                    f"the archive holds data but its exclusion lists are gone; {_RESTORE_RIGHTS}"
                )
            conn.execute(
                "INSERT INTO rights.key_checks (name, value) VALUES ('pepper', %s), (%s, %s)",
                (
                    keyring.pepper_check(),
                    f"kek:{keyring.kek_id}",
                    crypto.seal(keyring.kek, b"ok", f"kek-check:{keyring.kek_id}".encode()),
                ),
            )
        return True

    @staticmethod
    def _verify(rows: dict[str, bytes], keyring: Keyring) -> None:
        if not hmac.compare_digest(rows.get("pepper", b""), keyring.pepper_check()):
            raise RightsNotReadyError("the pepper doesn't match the rights schema; capture stops")
        sealed = rows.get(f"kek:{keyring.kek_id}")
        if sealed is None:
            raise RightsNotReadyError(f"no check value for KEK {keyring.kek_id!r}")
        try:
            crypto.open_sealed(keyring.kek, sealed, f"kek-check:{keyring.kek_id}".encode())
        except crypto.CryptoError:
            raise RightsNotReadyError(
                f"the KEK doesn't match its check value ({keyring.kek_id!r})"
            ) from None

    def check_rights(self) -> None:
        try:
            rows = {
                str(r[0]): bytes(r[1])
                for r in self._execute("SELECT name, value FROM rights.key_checks").fetchall()
            }
        except psycopg.Error as exc:
            raise StoreError.of(exc) from None
        if not rows:
            raise RightsNotReadyError(
                "the rights schema isn't initialized: run `icearchive rights init`"
            )
        self._verify(rows, self.keyring)

    # ---------- transactions and locks ----------

    def _execute(
        self, sql: LiteralString, params: Sequence[Any] = ()
    ) -> psycopg.Cursor[tuple[Any, ...]]:
        """Every query goes through here, so no error carries IDs or values out of the store."""
        try:
            return self.conn.execute(sql, params)
        except psycopg.Error as exc:
            raise StoreError.of(exc) from None

    @contextmanager
    def _write(self) -> Iterator[None]:
        """One transaction; keys made inside are cached only if it commits; errors lose detail.

        An error before the commit was sent means nothing was written. After that, the outcome is
        unknown (:class:`CommitUnknownError`), and ``_commit_sent`` says so to the caller.
        """
        self._txn_keys = {}
        self._commit_sent = False
        try:
            with self.conn.transaction():
                yield
                self._commit_sent = True
        except psycopg.Error as exc:
            self._txn_keys = {}
            if self._commit_sent:
                raise CommitUnknownError("the commit's outcome is unknown", exc.sqlstate) from None
            raise StoreError.of(exc) from None
        except BaseException:
            self._txn_keys = {}
            raise
        self._keys.update(self._txn_keys)
        self._txn_keys = {}

    @contextmanager
    def _write_files(self) -> Iterator[list[str]]:
        """A write that also puts files on the volume. If it certainly failed, they are removed; if
        its outcome is unknown they stay, because rows may point at them, and the orphan sweep
        settles it."""
        written: list[str] = []
        try:
            with self._write():
                yield written
        except BaseException:
            if not self._commit_sent:
                for path in written:
                    with suppress(OSError):  # the orphan sweep gets it
                        self.blobs.delete(path)
            raise

    def _lock_member(self, author_id: int, exclusive: bool) -> None:
        key = _int32(int.from_bytes(self.keyring.author_hash(author_id)[:8], "big"))
        if exclusive:
            self._execute("SELECT pg_advisory_xact_lock(%s, %s)", (_MEMBER_LOCK, key))
        else:
            self._execute("SELECT pg_advisory_xact_lock_shared(%s, %s)", (_MEMBER_LOCK, key))

    def _lock_mentions(self) -> None:
        """Inside a write that seals a text, and before any other lock: see
        :meth:`forget_mentions`, which waits for all of these at once."""
        self._execute("SELECT pg_advisory_xact_lock_shared(%s, 0)", (_MENTIONS_LOCK,))

    def _lock_message(self, message_id: int) -> None:
        self._execute("SELECT lock_message(%s)", (message_id,))

    def _admit(self, author: Author) -> bool:
        """Inside a write: lock the member, then check they may be stored."""
        if self._is_unwanted_bot(author):
            return False
        self._lock_member(author.id, exclusive=False)
        return not self.is_excluded(author.id)

    def _is_unwanted_bot(self, author: Author) -> bool:
        return (author.is_bot or author.webhook) and not self.policy.capture_bots

    # ---------- members' choices ----------

    def is_excluded(self, author_id: int) -> bool:
        """True if the member left and isn't back."""
        row = self._execute(
            "SELECT EXISTS (SELECT 1 FROM rights.leavers WHERE author_hash = %s"
            " AND returned_at IS NULL),"
            " (SELECT count(*) FROM keystore.author_keys WHERE destroyed_at IS NOT NULL)",
            (self.keyring.author_hash(author_id),),
        ).fetchone()
        assert row is not None  # noqa: S101 (a SELECT without FROM always has a row)
        self._notice_leaving(int(row[1]))
        return bool(row[0])

    def _notice_leaving(self, destroyed: int) -> None:
        """Forget every cached key once any was destroyed, here or by another process."""
        if destroyed != self._destroyed_seen:
            self._keys.clear()
            self._destroyed_seen = destroyed

    def _left_before_writing(self, messages: Sequence[Message]) -> set[int]:
        """Which of these are of somebody who was out when they wrote them, or is out now, or left
        and came back since. An opt-out takes everything older along, for good; when a message was
        edited makes no difference."""
        hashes = {m.author.id: self.keyring.author_hash(m.author.id) for m in messages}
        back = {
            bytes(r[0]): r[1]
            for r in self._execute(
                "SELECT author_hash, returned_at FROM rights.leavers WHERE author_hash = ANY(%s)",
                (list(hashes.values()),),
            )
        }
        return {
            m.id
            for m in messages
            if hashes[m.author.id] in back
            and not self._is_unwanted_bot(m.author)
            and (
                (since := back[hashes[m.author.id]]) is None  # still out
                or m.created_at <= since
            )
        }

    def _written_before_return(self, author_id: int, when: datetime) -> bool:
        row = self._execute(
            "SELECT 1 FROM rights.leavers WHERE author_hash = %s AND %s <= returned_at",
            (self.keyring.author_hash(author_id), when),
        ).fetchone()
        return row is not None

    def opt_out(self, author_id: int) -> int:
        """A member leaves the archive, and may come back. Everything of theirs is removed, for
        good: see :meth:`_leave`. Returns the files removed."""
        return self._leave(author_id, for_good=False)

    def erase(self, author_id: int) -> int:
        """As :meth:`opt_out`, but there is no way back."""
        return self._leave(author_id, for_good=True)

    def _leave(self, author_id: int, for_good: bool) -> int:
        """One step: their messages, files, names and key go, and placeholders stand where they
        wrote (``remove_member``, migration 0012). Waits for their writes already in flight. Others'
        mentions of them are read as "someone" from now on, and overwritten by
        :meth:`forget_mentions`."""
        with self._write():
            self._lock_member(author_id, exclusive=True)
            self._execute(
                "INSERT INTO rights.leavers AS l (author_hash, for_good) VALUES (%s, %s)"
                " ON CONFLICT (author_hash) DO UPDATE SET returned_at = NULL,"
                " for_good = l.for_good OR EXCLUDED.for_good,"
                " mentions_gone = l.returned_at IS NULL AND l.mentions_gone",
                (self.keyring.author_hash(author_id), for_good),
            )
            paths = self._remove_member(author_id)
        self._keys.pop(author_id, None)
        return self.sweep(paths)

    def _remove_member(self, author_id: int, until: datetime | None = None) -> list[str]:
        return [
            str(r[0])
            for r in self._execute(
                "SELECT * FROM remove_member(%s, %s, %s)", (author_id, sorted(SAID), until)
            )
        ]

    def remove_who_left(self) -> int:
        """Remove again what is stored of people who left: a restored backup can hold it. Returns
        how many members that concerned."""
        known = [
            int(r[0])
            for r in self._execute(  # the keys have a backup of their own: it can know others
                "SELECT author_id FROM authors UNION SELECT author_id FROM keystore.author_keys"
                " WHERE author_id IS NOT NULL ORDER BY author_id"
            )
        ]
        listed = {
            bytes(r[0]) for r in self._execute("SELECT author_hash FROM rights.leavers").fetchall()
        }
        paths: list[str] = []
        found = [a for a in known if self.keyring.author_hash(a) in listed]
        for author_id in found:
            with self._write():
                self._lock_member(author_id, exclusive=True)
                row = self._execute(
                    "SELECT returned_at FROM rights.leavers WHERE author_hash = %s",
                    (self.keyring.author_hash(author_id),),
                ).fetchone()
                if row is not None:
                    paths += self._remove_member(author_id, row[0])
            self._keys.pop(author_id, None)
        self.sweep(paths)
        return len(found)

    def opt_in(self, author_id: int, at: datetime | None = None) -> None:
        """Archive a member again, from now on. What is older stays removed and is never read
        again. ``at``: the time by Discord's clock, which times the messages; None: by this one."""
        with self._write():
            self._lock_member(author_id, exclusive=True)
            self._execute(
                "UPDATE rights.leavers SET returned_at = coalesce(%s, now())"
                " WHERE author_hash = %s AND NOT for_good AND returned_at IS NULL",
                (at, self.keyring.author_hash(author_id)),
            )

    # ---------- mentions of people who left ----------

    def _leavers(self) -> dict[str, datetime | None]:
        """The pseudonym of everybody who left, and when they came back."""
        return {
            self.keyring.mention_of(bytes(r[0])): r[1]
            for r in self._execute("SELECT author_hash, returned_at FROM rights.leavers")
        }

    def forget_mentions(self, batch: int = _BATCH) -> int:
        """Overwrite the pseudonyms of people who left in what others wrote: messages, the names of
        files, and the names of threads. A job for every day; until it ran, they are replaced when
        the text is read. Returns how many texts were changed. Interrupted, it begins again."""
        with self._write():
            # If one of them leaves again meanwhile, that sets it back, and it is done again.
            todo = self._execute(
                "UPDATE rights.leavers SET mentions_gone = NULL WHERE mentions_gone IS NOT TRUE"
            ).rowcount
        if not todo:
            return 0
        # Whoever seals a text just now may not know yet that they left. Wait for those; whoever
        # begins after this knows it.
        with self._write():
            self._execute("SELECT pg_advisory_xact_lock(%s, 0)", (_MENTIONS_LOCK,))
        leavers, changed = self._leavers(), 0
        for select, update, label in _SEALED_TEXTS:
            last = (0, -1)
            while True:
                with self._write():
                    rows = self._execute(select, (*last, batch)).fetchall()
                    for first, second, when, key_id, wrapped, sealed in rows:
                        last, ad = (int(first), int(second)), label.format(first, second).encode()
                        try:
                            key = self._open(str(key_id), wrapped)
                            old = crypto.open_sealed(key, bytes(sealed), ad)
                        except crypto.CryptoError:
                            continue  # nobody can read it, so it says nothing
                        new = _forget(old.decode(), leavers, when).encode()
                        if new != old:
                            self._execute(update, (crypto.seal(key, new, ad), first, second))
                            changed += 1
                if len(rows) < batch:
                    break
        with self._write():
            self._execute(
                "UPDATE rights.leavers SET mentions_gone = true WHERE mentions_gone IS NULL"
            )
        return changed

    def member(self, author_id: int) -> MemberState:
        """What the operator needs to see before acting on a member's request."""
        digest = self.keyring.author_hash(author_id)
        row = self._execute(
            "SELECT EXISTS (SELECT 1 FROM rights.leavers WHERE author_hash = %s AND for_good),"
            " EXISTS (SELECT 1 FROM rights.leavers WHERE author_hash = %s"
            " AND returned_at IS NULL),"
            " count(*), (min(created_at) AT TIME ZONE 'UTC')::date,"
            " (max(created_at) AT TIME ZONE 'UTC')::date,"
            " (SELECT count(*) FROM attachments a JOIN messages m USING (message_id)"
            " WHERE m.author_id = %s AND a.blob_path IS NOT NULL)"
            " FROM messages WHERE author_id = %s",
            (digest, digest, author_id, author_id),
        ).fetchone()
        if row is None:  # can't be: a count always answers
            raise StoreError("the database gave no answer")
        return MemberState(bool(row[0]), bool(row[1]), int(row[2]), row[3], row[4], int(row[5]))

    def is_other_id(self, some_id: int) -> bool:
        """Whether this is the ID of a message, a channel or the server that the archive knows."""
        row = self._execute(
            "SELECT EXISTS (SELECT 1 FROM messages WHERE message_id = %s)"
            " OR EXISTS (SELECT 1 FROM redactions WHERE message_id = %s)"
            " OR EXISTS (SELECT 1 FROM channels WHERE channel_id = %s OR guild_id = %s)",
            (some_id,) * 4,
        ).fetchone()
        return bool(row and row[0])

    def sees_its_files(self) -> bool:
        """False if files are recorded, but none of the latest is there: then this is probably a
        machine or container without the volume."""
        latest = self._execute(
            "SELECT blob_path FROM attachments WHERE blob_path IS NOT NULL"
            " ORDER BY attachment_id DESC LIMIT 20"
        ).fetchall()
        return not latest or any(self.blobs.exists(str(r[0])) for r in latest)

    def files_to_sweep(self) -> int:
        """Files that no message has any more, but that couldn't be deleted yet."""
        row = self._execute("SELECT count(*) FROM blob_garbage").fetchone()
        return int(row[0]) if row else 0

    # ---------- the server ----------

    def ensure_guild(self, guild_id: int, name: str) -> None:
        with self._write():
            self._execute(
                "INSERT INTO guilds (guild_id, name) VALUES (%s, %s)"
                " ON CONFLICT (guild_id) DO UPDATE SET name = EXCLUDED.name",
                (guild_id, name),
            )

    def save_channel(
        self,
        channel: Channel,
        archived: bool | None = None,
        listing: Listing | None = None,
    ) -> ChannelSaved:
        """Record a channel or thread; return what was done. ``archived`` (on the admin's list)
        changes only when given; a new one starts unlisted.

        ``listing`` comes with ``archived=True``, from a run that saw the channel listed. If it had
        been off the list since an earlier run, the time in between becomes a :class:`Gap`, in this
        same transaction: a stop can't leave the one without the other.

        Nothing is stored for a deleted channel, nor for a thread whose channel is deleted or isn't
        stored: save the channel first.

        A thread's name is its starter's words: it is sealed with their key, and left out when

        * the message it was started from isn't stored: a thread often has that message's words as
          its name, and nobody can tell a thread without one (``may_have_name``, migration 0012). A
          post's title in a forum is a text of its own;
        * they aren't known as a person yet: a bot's thread can be named after a member ("help-…"),
          and nothing would remove that with the member's data. Save the thread again once
          something of theirs is stored;
        * they left, or started it before they came back;
        * the thread is private, or not known to be public, and isn't listed;
        * it was started in a gap;
        * the thread is older than its channel's retention.

        Books show a thread without a name under a neutral one.
        """
        with self._write():
            if archived is False:
                self._note_unlisting(channel.id)
            if not channel.is_thread:
                if not self._note_listing(channel.id, listing, bool(archived)):
                    return ChannelSaved.TIME_NOT_LATER
                return self._store_channel(channel, channel.name, archived, listing=listing)
            self._lock_mentions()
            author = self._thread_owner(channel.owner_id)  # locks the member before any row
            # A thread has the ID of the message it was started from. That message must not be
            # removed just now: its name would be stored behind the removal's back.
            self._lock_message(channel.id)
            self._execute(
                "SELECT 1 FROM messages WHERE message_id = %s FOR KEY SHARE", (channel.id,)
            )
            parent = self._execute(
                "SELECT deleted_at IS NOT NULL, retention_days, may_have_name(%s, channel_id)"
                " FROM channels WHERE channel_id = %s FOR KEY SHARE",
                (channel.id, channel.parent_id),
            ).fetchone()
            if parent is None:
                return ChannelSaved.PARENT_NOT_STORED
            if parent[0]:
                return ChannelSaved.DELETED
            if not self._note_listing(channel.id, listing, bool(archived)):
                return ChannelSaved.TIME_NOT_LATER
            stored = self._execute(
                "SELECT archived, retention_days, listed_itself FROM channels"
                " WHERE channel_id = %s FOR NO KEY UPDATE",
                (channel.id,),
            ).fetchone()
            itself = listing.itself if listing else bool(stored and stored[2])
            started = snowflake_time(channel.id)
            listed = archived if archived is not None else bool(stored and stored[0])
            cutoff = _cutoff(parent[1], stored[1] if stored else None)
            expired = cutoff is not None and started < cutoff
            if not parent[2] or expired or (channel.private is not False and not listed):
                return self._store_channel(channel, None, archived, drop_name=True, listing=listing)
            if (
                author is None
                or self._written_before_return(author.id, started)
                or self._in_gap(channel.id, None if itself else channel.parent_id, started)
            ):
                return self._store_channel(channel, None, archived, listing=listing)
            try:
                key_id, data_key = self._author_key(author)
            except crypto.CryptoError:  # a damaged key costs the name, not the thread
                return self._store_channel(channel, None, archived, listing=listing)
            name = _forget(pseudonymize_text(self.keyring, channel.name), self._leavers(), started)
            sealed = crypto.seal(data_key, name.encode(), f"channel:{channel.id}:name".encode())
            return self._store_channel(
                channel, None, archived, (author.id, key_id, sealed), listing=listing
            )

    def _open_name(self, channel_id: int, sealed: bytes, key_id: str, wrapped: bytes) -> str:
        return crypto.open_sealed(
            self._open(key_id, wrapped), bytes(sealed), f"channel:{channel_id}:name".encode()
        ).decode()

    def _store_channel(
        self,
        channel: Channel,
        name: str | None,
        archived: bool | None,
        sealed_name: tuple[int, str, bytes] | None = None,
        drop_name: bool = False,
        listing: Listing | None = None,
    ) -> ChannelSaved:
        """Write the row. A sealed name already stored stays unless ``drop_name``."""
        owner, key_id, sealed = sealed_name or (None, None, None)
        row = self._execute(
            "INSERT INTO channels AS c (channel_id, guild_id, parent_id, kind, name, archived,"
            " owner_id, name_key_id, sealed_name, listed_at, listed_itself, private)"
            " VALUES (%s, %s, %s, %s, %s, coalesce(%s, false), %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (channel_id) DO UPDATE SET name = EXCLUDED.name,"
            " parent_id = EXCLUDED.parent_id, archived = coalesce(%s, c.archived),"
            " listed_at = greatest(c.listed_at, EXCLUDED.listed_at),"
            " listed_itself = coalesce(%s, c.listed_itself),"
            " private = coalesce(EXCLUDED.private, c.private),"
            " owner_id = CASE WHEN %s THEN NULL ELSE coalesce(EXCLUDED.owner_id, c.owner_id) END,"
            " name_key_id = CASE WHEN %s THEN NULL"
            " ELSE coalesce(EXCLUDED.name_key_id, c.name_key_id) END,"
            " sealed_name = CASE WHEN %s THEN NULL"
            " ELSE coalesce(EXCLUDED.sealed_name, c.sealed_name) END"
            " WHERE c.deleted_at IS NULL RETURNING 1",
            (
                channel.id,
                channel.guild_id,
                channel.parent_id,
                channel.kind,
                name,
                archived,
                owner,
                key_id,
                sealed,
                listing.at if listing else None,
                bool(listing and listing.itself),
                channel.private if channel.is_thread else None,
                archived,
                listing.itself if listing else None,
                drop_name,
                drop_name,
                drop_name,
            ),
        ).fetchone()
        return ChannelSaved.DELETED if row is None else ChannelSaved.STORED

    def _note_listing(self, channel_id: int, listing: Listing | None, archived: bool) -> bool:
        """Inside a write, before the row changes: if this puts the channel back on the list, note
        what was missed. The end is rounded up, because the time given is only exact to a second.

        Returns False, with nothing written, if the time isn't later than the one the channel was
        last seen listed at: one of the two is wrong, and the gap would be too. Raises ValueError if
        the channel was off the list and nobody says when it was seen there again."""
        if listing is None:
            if (
                archived
                and self._execute(
                    "SELECT 1 FROM rights.off_list WHERE channel_id = %s", (channel_id,)
                ).fetchone()
            ):
                raise ValueError(
                    "back on the list: save it with a listing, or a gap goes unnoticed"
                )
            return True
        row = self._execute(
            "SELECT since FROM rights.off_list WHERE channel_id = %s FOR UPDATE", (channel_id,)
        ).fetchone()
        if row is None:
            return True
        if listing.at <= row[0]:
            return False
        self._execute("DELETE FROM rights.off_list WHERE channel_id = %s", (channel_id,))
        self._execute(
            "INSERT INTO rights.capture_gaps (channel_id, started_at, ended_at)"
            " VALUES (%s, %s, %s) ON CONFLICT (channel_id, started_at) DO UPDATE SET"
            " ended_at = greatest(rights.capture_gaps.ended_at, EXCLUDED.ended_at),"
            " asked_at = NULL",
            (channel_id, row[0], listing.at + timedelta(seconds=1)),
        )
        return True

    def _note_unlisting(self, channel_id: int) -> None:
        """Inside a write, before the row changes: remember since when, by the last run that saw it
        listed. An entry that is there already stays, because it is the older one."""
        self._execute(
            "INSERT INTO rights.off_list (channel_id, since)"
            " SELECT channel_id, listed_at FROM channels WHERE channel_id = %s AND archived"
            " AND listed_at IS NOT NULL AND deleted_at IS NULL ON CONFLICT DO NOTHING",
            (channel_id,),
        )

    def _in_gap(self, channel_id: int, parent_id: int | None, when: datetime) -> bool:
        ids = [c for c in (channel_id, parent_id) if c is not None]
        row = self._execute(
            "SELECT EXISTS (SELECT 1 FROM rights.capture_gaps WHERE channel_id = ANY(%s)"
            " AND started_at < %s AND ended_at >= %s AND asked_at IS NULL)",
            (ids, when, when),
        ).fetchone()
        return bool(row and row[0])

    def gaps(self) -> list[Gap]:
        """Everything that was passed over because a channel was off the list."""
        return [
            Gap(int(r[0]), r[1], r[2], bool(r[3]))
            for r in self._execute(
                "SELECT channel_id, started_at, ended_at, asked_at IS NOT NULL"
                " FROM rights.capture_gaps"
                " ORDER BY channel_id, started_at"
            )
        ]

    def read_passed_over(self, channel_id: int) -> int:
        """The operator wants what was posted while the channel was off the list, in its threads
        too. Only marks the gaps, so it can be called while a run is reading; a run reads them and
        then calls :meth:`gap_was_read`. Returns how many gaps that concerns.

        "Its threads" are the ones known to be public. A private one has to be asked for by its own
        ID. A public thread that is listed through its channel is refused: its channel's gap would
        still hold its messages back, so the channel is the one to ask for.
        """
        with self._write():
            row = self._execute(
                "SELECT kind = 'thread' AND private IS FALSE AND NOT listed_itself FROM channels"
                " WHERE channel_id = %s",
                (channel_id,),
            ).fetchone()
            if row and row[0]:
                raise ValueError("this thread is listed through its channel: ask for the channel")
            return self._execute(
                "UPDATE rights.capture_gaps SET asked_at = now() WHERE asked_at IS NULL"
                " AND (channel_id = %s OR channel_id IN (SELECT channel_id FROM channels"
                " WHERE parent_id = %s AND kind = 'thread' AND private IS FALSE))",
                (channel_id, channel_id),
            ).rowcount

    def gap_was_read(self, gap: Gap) -> None:
        """Every channel and thread the gap covers was read through it."""
        with self._write():
            self._execute(
                "DELETE FROM rights.capture_gaps WHERE channel_id = %s AND started_at = %s"
                " AND ended_at = %s AND asked_at IS NOT NULL",
                (gap.channel_id, gap.start, gap.end),
            )

    def _thread_owner(self, owner_id: int | None) -> Author | None:
        """The thread's starter, locked, if they are known as a person whose words may be stored."""
        if owner_id is None or not self._admit(Author(owner_id)):
            return None
        row = self._execute(
            "SELECT is_bot FROM authors WHERE author_id = %s", (owner_id,)
        ).fetchone()
        return Author(owner_id) if row is not None and not row[0] else None

    def channel_name(self, channel_id: int) -> str | None:
        """A channel's name, or a thread's opened with its owner's key; None if there is none.

        A thread started from a message has the message's ID, and often its words as a name. So its
        name isn't shown while the message isn't: while it has a newer version nobody understands,
        and after a restore, until the thread was checked.
        """
        row = self._execute(
            "SELECT c.name, c.sealed_name, k.key_id::text, k.wrapped_key FROM channels c"
            " LEFT JOIN keystore.author_keys k ON k.key_id = c.name_key_id"
            " AND may_have_name(c.channel_id, c.parent_id) AND NOT is_hidden(c.channel_id)"
            " AND NOT is_unchecked(c.channel_id) WHERE c.channel_id = %s",
            (channel_id,),
        ).fetchone()
        if row is None or row[2] is None:
            return None if row is None else row[0]
        name = self._open_name(channel_id, row[1], str(row[2]), row[3])
        return _forget(name, self._leavers(), snowflake_time(channel_id))

    def _takes(self, channel_id: int, message_id: int, created_at: datetime) -> bool:
        """Inside a write: hold off a deletion of the message's channel, or of its thread's parent,
        and see whether they still take this message. Not once one was deleted; not when the message
        is past the retention, because the next run would only remove it again; and not when it is
        new and the channel is off the list, or was when it was posted."""
        row = self._execute(
            "SELECT deleted_at IS NOT NULL, retention_days,"
            " CASE WHEN kind = 'thread' THEN parent_id END, listed_itself, archived"
            " FROM channels WHERE channel_id = %s FOR KEY SHARE",
            (channel_id,),
        ).fetchone()
        if row is None:
            raise ChannelNotStoredError("the message's channel isn't stored yet")
        parent = None
        if row[2] is not None:
            parent = self._execute(
                "SELECT deleted_at IS NOT NULL, retention_days FROM channels"
                " WHERE channel_id = %s FOR KEY SHARE",
                (row[2],),
            ).fetchone()
        if row[0] or (parent and parent[0]):
            return False
        # What is stored still takes a newer text. (A gap starts with the last run that saw the
        # channel, and that run may have stored this message itself.)
        if (
            not row[4] or self._in_gap(channel_id, None if row[3] else row[2], created_at)
        ) and not self._is_stored(message_id):
            return False
        cutoff = _cutoff(row[1], parent[1] if parent else None)
        return cutoff is None or created_at >= cutoff

    def _is_stored(self, message_id: int) -> bool:
        row = self._execute(
            "SELECT 1 FROM messages WHERE message_id = %s", (message_id,)
        ).fetchone()
        return row is not None

    def stored_channels(self) -> list[StoredChannel]:
        """Every stored channel and thread that isn't marked deleted."""
        return [
            StoredChannel(int(r[0]), r[1], bool(r[2]), bool(r[3]), bool(r[4]), r[5])
            for r in self._execute(
                "SELECT channel_id, parent_id, kind = 'thread', archived, listed_itself, private"
                " FROM channels WHERE deleted_at IS NULL ORDER BY channel_id"
            )
        ]

    def unlist(self, channel_id: int) -> None:
        """Take a channel off the list by its ID alone, for one that can't be seen any more. A
        thread's name goes too: nobody can say now whether the thread is private."""
        with self._write():
            self._note_unlisting(channel_id)
            self._execute(
                "UPDATE channels SET archived = false, listed_itself = false, sealed_name = NULL,"
                " name_key_id = NULL, owner_id = NULL WHERE channel_id = %s",
                (channel_id,),
            )

    def claim_reading(self) -> None:
        """Make this connection the only one that reads into the store, until it closes."""
        row = self._execute("SELECT pg_try_advisory_lock(%s, 0)", (_READER_LOCK,)).fetchone()
        if not (row and row[0]):
            raise AlreadyReadingError("another process is reading into this store", retryable=True)

    def release_reading(self) -> None:
        self._execute("SELECT pg_advisory_unlock(%s, 0)", (_READER_LOCK,))

    def open_channels(self) -> list[int]:
        """Every stored channel and thread that isn't marked deleted, listed or not."""
        return [
            int(r[0])
            for r in self._execute(
                "SELECT channel_id FROM channels WHERE deleted_at IS NULL ORDER BY channel_id"
            )
        ]

    def redact_channel(self, channel_id: int) -> int | None:
        """A channel was **certainly** deleted on Discord: replace its messages, and those of its
        threads, with redaction records. Never call this for a channel that is only unreadable.

        Returns how many messages were removed, or **None for a channel that isn't stored**: there
        is nothing to remove, and the caller must not store it afterwards.

        Works in batches, each its own transaction. If it is interrupted, nothing new can be stored
        in the channel or its threads, and :meth:`finish_deleted_channels` does the rest.
        """
        if not self._mark_channel_deleted(channel_id):
            return None
        # Marking waited for threads in flight, and none can be added now, so this list is complete.
        threads = [
            int(r[0])
            for r in self._execute(
                "SELECT channel_id FROM channels WHERE parent_id = %s AND kind = 'thread'"
                " ORDER BY channel_id",
                (channel_id,),
            )
        ]
        for thread_id in threads:
            self._mark_channel_deleted(thread_id)
        return self._redact_batches(
            "SELECT message_id FROM messages WHERE channel_id = ANY(%s)"
            " ORDER BY message_id LIMIT %s",
            ([channel_id, *threads],),
            "deleted_on_discord",
        )

    def unfinished_deletions(self) -> list[int]:
        """Channels marked deleted that still have messages, or threads not marked yet."""
        return [
            int(r[0])
            for r in self._execute(
                "SELECT c.channel_id FROM channels c WHERE c.deleted_at IS NOT NULL AND ("
                " EXISTS (SELECT 1 FROM messages m WHERE m.channel_id = c.channel_id)"
                " OR EXISTS (SELECT 1 FROM channels t WHERE t.parent_id = c.channel_id"
                " AND t.kind = 'thread' AND t.deleted_at IS NULL)) ORDER BY c.channel_id"
            )
        ]

    def finish_deleted_channels(self) -> int:
        """Finish channel deletions that were interrupted; return how many messages were removed.

        For start-up and the periodic run. Stops at the first that fails; a caller that wants to go
        on with the others calls :meth:`redact_channel` for each of :meth:`unfinished_deletions`.
        """
        return sum(self.redact_channel(c) or 0 for c in self.unfinished_deletions())

    def _mark_channel_deleted(self, channel_id: int) -> bool:
        """Mark it, and return whether it is stored. One channel per transaction, so this never
        holds one while waiting for another. FOR UPDATE waits for writes in flight to it and to its
        threads; later ones see the mark."""
        with self._write():
            row = self._execute(
                "SELECT 1 FROM channels WHERE channel_id = %s FOR UPDATE", (channel_id,)
            ).fetchone()
            self._execute(
                "UPDATE channels SET deleted_at = coalesce(deleted_at, now()), sealed_name = NULL,"
                " name_key_id = NULL, owner_id = NULL WHERE channel_id = %s",
                (channel_id,),
            )
            # What was passed over there can't be read any more.
            self._execute("DELETE FROM rights.capture_gaps WHERE channel_id = %s", (channel_id,))
            # Nor what was never stored. A stored message stays hidden until its own turn.
            self._execute(
                "DELETE FROM refused_messages r WHERE channel_id = %s AND NOT EXISTS"
                " (SELECT 1 FROM messages m WHERE m.message_id = r.message_id)",
                (channel_id,),
            )
        return row is not None

    def _redact_batches(self, select: LiteralString, params: tuple[Any, ...], reason: str) -> int:
        """Remove the messages ``select`` finds, a batch per transaction; its last parameter is the
        batch size, and it must return ascending IDs."""
        total = 0
        while True:
            with self._write():
                ids = [int(r[0]) for r in self._execute(select, (*params, _BATCH))]
                paths = [
                    str(r[0])
                    for mid in ids
                    for r in self._execute("SELECT * FROM redact_message(%s, %s)", (mid, reason))
                ]
            self.sweep(paths)
            if not ids:
                return total
            total += len(ids)

    def apply_retention(self, now: datetime | None = None) -> int:
        """Remove messages older than their channel's ``retention_days``, in batches, and log each
        channel's run. Returns how many were removed.

        A channel's retention covers its threads: their messages, and the names of threads started
        before the cutoff. A thread with its own value gets both runs, so the shorter one counts.
        """
        when = now or datetime.now(UTC)
        channels = self._execute(
            "SELECT channel_id, retention_days FROM channels WHERE retention_days IS NOT NULL"
            " ORDER BY channel_id"
        ).fetchall()
        total = 0
        for channel_id, days in channels:
            cutoff = when - timedelta(days=int(days))
            covered = [
                int(r[0])
                for r in self._execute(
                    "SELECT channel_id FROM channels WHERE channel_id = %s"
                    " OR (parent_id = %s AND kind = 'thread') ORDER BY channel_id",
                    (channel_id, channel_id),
                )
            ]
            removed = self._redact_batches(
                "SELECT message_id FROM messages WHERE channel_id = ANY(%s) AND created_at < %s"
                " ORDER BY message_id LIMIT %s",
                (covered, cutoff),
                "retention",
            )
            for old in (c for c in covered if snowflake_time(c) < cutoff):
                with self._write():
                    self._execute(
                        "UPDATE channels SET sealed_name = NULL, name_key_id = NULL,"
                        " owner_id = NULL WHERE channel_id = %s AND kind = 'thread'",
                        (old,),
                    )
            with self._write():
                self._execute(
                    "DELETE FROM refused_messages WHERE channel_id = ANY(%s) AND message_id <= %s",
                    (covered, snowflake_at(cutoff)),
                )
                self._execute(
                    "INSERT INTO retention_runs (ran_at, channel_id, cutoff, redacted)"
                    " VALUES (%s, %s, %s, %s)",
                    (when, channel_id, cutoff, removed),
                )
            total += removed
        return total

    # ---------- capture progress ----------

    def cursor(self, channel_id: int) -> Cursor:
        row = self._execute(
            "SELECT oldest_message_id, newest_message_id, backfill_done FROM capture_cursors"
            " WHERE channel_id = %s",
            (channel_id,),
        ).fetchone()
        return Cursor() if row is None else Cursor(row[0], row[1], bool(row[2]))

    def advance_cursor(
        self,
        channel_id: int,
        oldest: int | None = None,
        newest: int | None = None,
        backfill_done: bool = False,
        refused: Sequence[int] = (),
        understood: Sequence[int] = (),
        read_at: datetime | None = None,
        stretch: Stretch | None = None,
        ahead: Sequence[Message] = (),
    ) -> Cursor:
        """Widen what was seen. It never narrows, and a finished backfill stays finished, so
        repeating or reordering calls does no harm. Call it after the messages are stored.

        ``refused``, ``understood`` and ``read_at`` as in :meth:`note_refused`. In the same
        transaction: a stop can't leave a message behind the cursor that nobody knows of.

        ``stretch``: what was read, backwards. It settles the placeholders there, and ``oldest`` and
        ``newest`` needn't be given: the cursor keeps only IDs of entries and of bots. So it can
        stay behind what was read; the returned ``edge`` says where to go on.
        ``ahead``: what was read forwards; ``newest`` needn't be given either."""
        edge = Edge()
        with self._write():
            many = self._note_refused(channel_id, refused, understood, read_at)
            if stretch is not None:
                edge, kept = self._settle(channel_id, stretch)
                oldest, newest = min(kept, default=None), max(kept, default=None)
            if ahead:
                self._place(channel_id, ahead)
                newest = max(self._may_be_remembered(channel_id, ahead), default=newest)
            self._execute(
                "INSERT INTO capture_cursors AS c"
                " (channel_id, oldest_message_id, newest_message_id, backfill_done)"
                " VALUES (%s, %s, %s, %s) ON CONFLICT (channel_id) DO UPDATE SET"
                " oldest_message_id = least(c.oldest_message_id, EXCLUDED.oldest_message_id),"
                " newest_message_id = greatest(c.newest_message_id, EXCLUDED.newest_message_id),"
                " backfill_done = c.backfill_done OR EXCLUDED.backfill_done, updated_at = now()",
                (channel_id, oldest, newest, backfill_done),
            )
            if many:
                self._owe([channel_id])
        return replace(self.cursor(channel_id), edge=edge)

    def note_refused(
        self,
        channel_id: int,
        refused: Sequence[int],
        understood: Sequence[int],
        read_at: datetime | None = None,
        passed: bool = True,
    ) -> None:
        """After messages were read: remember those that couldn't be stored, and forget those that
        were read properly this time, whether the archive wanted them or not. A stored message that
        is refused has a newer version: its text isn't shown until then.

        ``read_at``: :meth:`now` from before Discord was asked for them. A page can be older than a
        refusal that came in meanwhile, and then it takes nothing back; nor does it without
        ``read_at``.
        ``passed``: False if reading stopped in front of them. Then only stored ones matter; the
        others are read again."""
        with self._write():
            if self._note_refused(channel_id, refused, understood, read_at, passed):
                self._owe([channel_id])

    def _note_refused(
        self,
        channel_id: int,
        refused: Sequence[int],
        understood: Sequence[int],
        read_at: datetime | None,
        passed: bool = True,
        cause: Cause = Cause.NOT_UNDERSTOOD,
    ) -> bool:
        """Inside a write. Returns whether too many messages of the channel are waiting to be asked
        for: then the caller owes it a check, as its last step."""
        refused = sorted(set(refused))
        for mid in refused:
            self._lock_message(mid)  # a deletion on its way must not come in between
        keep = []
        for mid in refused:
            stored = self._is_stored(mid)
            if self._removed(mid) or not (passed or stored):
                continue
            # Not missing: what is past the retention, was passed over with a gap or off the list,
            # or belongs to a deleted channel. What is stored is out of date all the same, until it
            # is removed.
            if self._takes(channel_id, mid, snowflake_time(mid)) or stored:
                keep.append(mid)
        self._execute(  # all of them in one order, before some are written and others go
            "SELECT 1 FROM refused_messages WHERE message_id = ANY(%s)"
            " ORDER BY message_id FOR UPDATE",
            ([*keep, *understood],),
        )
        for mid in keep:
            self._refuse(channel_id, mid, cause, read_at)
        self._understood(understood, read_at)
        return self._too_many_questions(channel_id)

    def _refuse(
        self, channel_id: int, message_id: int, cause: Cause, read_at: datetime | None
    ) -> None:
        """Note the refusal, or its new time. If an event refused it (no ``read_at``), Discord is to
        be asked for the message. A reading asks nothing more, and answers what an event asked, if
        it began long enough after that."""
        event = read_at is None
        self._execute(
            "INSERT INTO refused_messages AS r (message_id, channel_id, cause, asked_at)"
            " VALUES (%s, %s, %s, CASE WHEN %s THEN NULL ELSE now() END)"
            " ON CONFLICT (message_id) DO UPDATE"
            " SET refused_at = greatest(r.refused_at, now()),"
            " cause = CASE WHEN %s OR r.refused_at < %s::timestamptz THEN EXCLUDED.cause"
            " ELSE r.cause END,"
            " asked_at = CASE WHEN %s THEN NULL WHEN r.refused_at < %s::timestamptz THEN now()"
            " ELSE r.asked_at END",
            (
                message_id,
                channel_id,
                cause.value,
                event,
                event,
                self._certain(read_at),
                event,
                self._certain(read_at),
            ),
        )

    def _certain(self, read_at: datetime | None) -> datetime | None:
        """What happened before this was surely known to Discord when it was asked."""
        return None if read_at is None else read_at - self.answers_lag

    def _understood(self, message_ids: Sequence[int], read_at: datetime | None) -> None:
        """Forget that these were refused, if that happened long enough before ``read_at``.
        Otherwise what was read may be older than what was refused. Without ``read_at`` nobody can
        tell, so nothing is forgotten. Both times are the database's; Discord's edit time would be
        another clock."""
        if message_ids and read_at is not None:
            self._execute(
                "DELETE FROM refused_messages WHERE message_id = ANY(%s) AND refused_at < %s",
                (list(message_ids), self._certain(read_at)),
            )

    def _ask_if_refused(self, channel_id: int, message_id: int) -> None:
        """At the end of a write that stored a version of the message. If it is still refused, that
        version may be the older one: the message stays hidden, and Discord is asked for it."""
        self._execute(
            "UPDATE refused_messages SET asked_at = NULL WHERE message_id = %s", (message_id,)
        )
        if self._too_many_questions(channel_id):
            self._owe([channel_id])

    def _too_many_questions(self, channel_id: int) -> bool:
        """Inside a write: whether a check of the channel is better than asking for each message.
        Then none of them is asked for by itself, and the caller owes the check. So a change of
        format can't keep the reader from everything else."""
        row = self._execute(
            "SELECT count(*) FROM refused_messages WHERE channel_id = %s AND asked_at IS NULL",
            (channel_id,),
        ).fetchone()
        if row is None or row[0] <= MANY_QUESTIONS:
            return False
        self._execute(
            "UPDATE refused_messages SET asked_at = now() WHERE message_id IN (SELECT message_id"
            " FROM refused_messages WHERE channel_id = %s AND asked_at IS NULL"
            " ORDER BY message_id FOR UPDATE)",
            (channel_id,),
        )
        return True

    def refused_messages(self) -> dict[int, tuple[int, ...]]:
        """Channel → IDs of messages that were read and passed, but never stored."""
        return self._refused_where(stored=False)

    def outdated_messages(self) -> dict[int, tuple[int, ...]]:
        """Channel → IDs of stored messages that have a newer version nobody could store. They
        aren't shown."""
        return self._refused_where(stored=True)

    def _refused_where(self, stored: bool) -> dict[int, tuple[int, ...]]:
        found: dict[int, tuple[int, ...]] = {}
        for channel_id, message_id in self._execute(
            "SELECT r.channel_id, r.message_id FROM refused_messages r WHERE %s ="
            " EXISTS (SELECT 1 FROM messages m WHERE m.message_id = r.message_id)"
            " ORDER BY r.channel_id, r.message_id",
            (stored,),
        ):
            found[int(channel_id)] = (*found.get(int(channel_id), ()), int(message_id))
        return found

    def now(self) -> datetime:
        """The database's clock. Ask before reading from Discord; see :meth:`note_refused`."""
        return cast(datetime, self._execute("SELECT clock_timestamp()").fetchall()[0][0])

    def _owe(self, channel_ids: Sequence[int] | None) -> int:
        """Inside a write: :meth:`icearchive.store.checks.Checks.owe`. Call it last, so that rows
        are always locked in the same order."""
        ids = None if channel_ids is None else list(channel_ids)
        return self._execute(
            "INSERT INTO capture_checks AS k (channel_id, owed_since)"
            " SELECT c.channel_id, now() FROM channels c WHERE c.deleted_at IS NULL"
            " AND (%s::bigint[] IS NULL OR c.channel_id = ANY(%s::bigint[]))"
            " AND (%s::bigint[] IS NOT NULL"
            " OR EXISTS (SELECT 1 FROM messages m WHERE m.channel_id = c.channel_id)"
            " OR EXISTS (SELECT 1 FROM refused_messages r WHERE r.channel_id = c.channel_id))"
            " ORDER BY c.channel_id"
            " ON CONFLICT (channel_id) DO UPDATE SET"
            " owed_since = coalesce(k.owed_since, now()),"
            " owed_again = CASE WHEN k.started_at IS NOT NULL"
            " THEN coalesce(k.owed_again, now()) END",
            (ids, ids, ids),
        ).rowcount

    def stored_ids(
        self, channel_id: int, after: int = 0, before: int | None = None, limit: int = 1000
    ) -> list[int]:
        """IDs of stored messages strictly between ``after`` and ``before``, ascending. Compared
        with the source's history, they show deletions that were missed."""
        return [
            int(r[0])
            for r in self._execute(
                "SELECT message_id FROM messages WHERE channel_id = %s AND message_id > %s"
                " AND (%s::bigint IS NULL OR message_id < %s::bigint) ORDER BY message_id LIMIT %s",
                (channel_id, after, before, before, limit),
            )
        ]

    # ---------- keys ----------

    def _author_key(self, author: Author) -> tuple[str, bytes]:
        """The member's live data key, made on first sight. Call inside :meth:`_write`."""
        cached = self._keys.get(author.id) or self._txn_keys.get(author.id)
        if cached:
            return cached
        self._execute(
            "INSERT INTO authors (author_id, is_bot) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (author.id, author.is_bot or author.webhook),
        )
        new_id, new_key = str(uuid.uuid4()), crypto.new_key()
        # Two writers may meet a new member at once: the partial unique index lets one key win.
        self._execute(
            "INSERT INTO keystore.author_keys (key_id, author_id, kek_id, wrapped_key)"
            " VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (author_id) WHERE destroyed_at IS NULL DO NOTHING",
            (
                new_id,
                author.id,
                self.keyring.kek_id,
                crypto.wrap_key(self.keyring.kek, new_key, new_id),
            ),
        )
        row = self._execute(
            "SELECT key_id::text, wrapped_key FROM keystore.author_keys"
            " WHERE author_id = %s AND destroyed_at IS NULL",
            (author.id,),
        ).fetchone()
        if row is None:
            raise StoreError("no live key for the member")
        key_id = str(row[0])
        data_key = new_key if key_id == new_id else self._open(key_id, row[1])
        self._txn_keys[author.id] = (key_id, data_key)
        return key_id, data_key

    def forget_cached_keys(self, author_id: int | None = None) -> None:
        """Drop unwrapped keys from memory (after somebody left elsewhere, or on shutdown).
        ``author_id``: only that member's."""
        if author_id is None:
            self._keys.clear()
        else:
            self._keys.pop(author_id, None)

    def _open(self, key_id: str, wrapped: Any) -> bytes:
        return crypto.unwrap_key(
            self.keyring.kek, None if wrapped is None else bytes(wrapped), key_id
        )

    # ---------- content ----------

    def _seal_revision(
        self,
        message_id: int,
        revision: int,
        edited_at: datetime | None,
        key: tuple[str, bytes],
        payload: dict[str, Any],
    ) -> None:
        sealed = crypto.seal(
            key[1],
            _json(payload),
            f"message:{message_id}:{revision}".encode(),
        )
        self._execute(
            "INSERT INTO message_revisions (message_id, revision, edited_at, key_id, sealed)"
            " VALUES (%s, %s, %s, %s, %s)",
            (message_id, revision, edited_at, key[0], sealed),
        )

    def _record_edit(
        self,
        message_id: int,
        edited_at: datetime,
        key: tuple[str, bytes],
        payload: dict[str, Any],
        keep_attachments: set[int] | None,
    ) -> None:
        """Apply an edit under the edit policy: the new text becomes the latest revision."""
        top = self._execute(
            "SELECT max(revision) FROM message_revisions WHERE message_id = %s", (message_id,)
        ).fetchone()
        revision = int(top[0]) + 1 if top and top[0] is not None else 1
        if not self.policy.keep_edit_history:
            self._execute("DELETE FROM message_revisions WHERE message_id = %s", (message_id,))
        self._seal_revision(message_id, revision, edited_at, key, payload)
        self._execute(
            "UPDATE messages SET edited_at = %s WHERE message_id = %s", (edited_at, message_id)
        )
        if keep_attachments is not None:  # an attachment removed by the edit is removed here too
            keep = list(keep_attachments)
            self._execute(
                "INSERT INTO blob_garbage (blob_path) SELECT blob_path FROM attachments"
                " WHERE message_id = %s AND blob_path IS NOT NULL AND NOT attachment_id = ANY(%s)"
                " ON CONFLICT DO NOTHING",
                (message_id, keep),
            )
            self._execute(
                "DELETE FROM attachments WHERE message_id = %s AND NOT attachment_id = ANY(%s)",
                (message_id, keep),
            )

    # ---------- placeholders: somebody who left wrote here ----------
    #
    # A placeholder holds the channel and the entry it comes after, nothing else (migration 0012).
    # So where a message arrives late, next to a placeholder, nothing stored says on which side of
    # it it belongs. Discord does: whoever reads a channel backwards sees both, and
    # :meth:`_settle` makes the placeholders there exactly what Discord shows. An event, or reading
    # forwards, only adds the one that is missing. Until the next check a placeholder can therefore
    # stand on the wrong side of a message that came late, or remain after its message was deleted;
    # never elsewhere.

    def _someone_wrote(
        self, channel_id: int, messages: Sequence[Message]
    ) -> tuple[set[int], set[int]]:
        """Inside a write: which of these get a placeholder, and which don't because the channel
        doesn't take them. Neither: a message that was deleted, or that Discord wrote itself."""
        left = self._left_before_writing(messages)
        theirs = [
            m for m in messages if m.id in left and m.kind in SAID and not self._removed(m.id)
        ]
        placed = {m.id for m in theirs if self._takes(channel_id, m.id, m.created_at)}
        return placed, {m.id for m in theirs} - placed

    def place_someone(self, channel_id: int, messages: Sequence[Message]) -> None:
        """Add what is missing, for messages that weren't read backwards, page by page."""
        with self._write():
            self._place(channel_id, messages)

    def _place(self, channel_id: int, messages: Sequence[Message]) -> None:
        found, _ = self._someone_wrote(channel_id, messages)
        if found:
            self._execute("SELECT lock_places()")
            self._execute(
                "INSERT INTO someone_wrote SELECT DISTINCT %s::bigint, entry_before(%s, t.id)"
                " FROM unnest(%s::bigint[]) AS t(id) ON CONFLICT DO NOTHING",
                (channel_id, channel_id, sorted(found)),
            )

    def settle_places(self, channel_id: int, stretch: Stretch) -> Edge:
        """Make the placeholders of a stretch that was read backwards what Discord shows. Returns
        where to go on."""
        with self._write():
            return self._settle(channel_id, stretch)[0]

    def _settle(self, channel_id: int, stretch: Stretch) -> tuple[Edge, list[int]]:
        """Inside a write, after the messages were stored. Also returns the IDs that may be
        remembered as a place to go on from (:meth:`_may_be_remembered`), without any that would
        leave out somebody above it.

        A placeholder is only taken away where Discord's answer was sure to know of everything: the
        entry after it is in the answer, too, or is older than it. So not as long as no entry was
        read above it. And not beside a message nobody understands, which could be theirs.

        Nor after the entry where the newest ones begin that were stored only after the question, as
        when a channel is read for the first time. Somebody may have written since, above them all,
        and before these were stored that was the place for it. If somebody who left is found
        further down, or leaves, it was theirs."""
        self._execute("SELECT lock_places()")
        edge, low, at = stretch.edge, stretch.low, stretch.edge.before
        theirs, not_taken = self._someone_wrote(channel_id, stretch.messages)
        left = self._left_before_writing(stretch.messages)
        unsure = {*stretch.unclear, *not_taken}
        read = {m.id for m in stretch.messages}
        rows = self._execute(
            "SELECT message_id, coalesce(at < %s, false), said FROM ("
            " SELECT message_id, captured_at AS at, kind = ANY(%s) AS said"
            " FROM messages WHERE channel_id = %s"
            " UNION ALL SELECT message_id, redacted_at, true"
            " FROM redactions WHERE channel_id = %s) AS e"
            " WHERE message_id >= %s AND (%s::bigint IS NULL OR message_id < %s::bigint)"
            " ORDER BY message_id",
            (self._certain(stretch.read_at), sorted(SAID), channel_id, channel_id, low, at, at),
        ).fetchall()
        known = [(int(r[0]), bool(r[1]) or int(r[0]) in read) for r in rows]
        at_entry = self._is_entry(channel_id, at)
        said_is_gone = self._none_is_left(channel_id, at, edge.said)
        someone_above = edge.someone or said_is_gone
        unsure_above = (edge.unsure and not at_entry) or (
            edge.said is None and self._none_is_left(channel_id, at, edge.above)
        )
        if low == 0:
            known.insert(0, (0, True))  # the channel's beginning counts as an entry here
        keep = edge.keep
        fresh = list(takewhile(lambda r: not r[1], reversed(rows)))
        if at is None and fresh:
            keep = self._entry_before(channel_id, int(fresh[-1][0]))
        if someone_above or any(
            m.kind in SAID for m in stretch.messages if m.id in left - not_taken
        ):
            keep = None
        there: list[int] = []
        not_there: list[int] = []
        for n, (entry, _) in enumerate(known):
            last = n == len(known) - 1
            end = None if last else known[n + 1][0]
            inside = {i for i in theirs | unsure if i > entry and (end is None or i < end)}
            if inside & theirs or (last and someone_above):
                there.append(entry)
            elif (
                not inside
                and not (last and unsure_above)
                and (at is not None if last else known[n + 1][1])
            ):
                not_there.append(entry)
        first = known[0][0] if known else None
        someone_below = any(first is None or i < first for i in theirs) or (
            first is None and someone_above
        )
        unsure_below = any(first is None or i < first for i in unsure) or (
            unsure_above if first is None else not known[0][1]
        )
        if low > 0:
            below = self._entry_before(channel_id, low)
            if someone_below:
                there.append(below)
            elif stretch.first_time and someone_above and known and not unsure_below:
                not_there.append(below)  # it stood there until something older was read
        self._execute(
            "DELETE FROM someone_wrote WHERE channel_id = %s AND after_id = ANY(%s)",
            (channel_id, [entry for entry in not_there if entry != keep]),
        )
        self._execute(
            "INSERT INTO someone_wrote SELECT %s::bigint, t.id FROM unnest(%s::bigint[]) AS t(id)"
            " ON CONFLICT DO NOTHING",
            (channel_id, there),
        )
        entries = {i for i, _ in known if i > 0}
        kept = []
        for i in self._may_be_remembered(channel_id, stretch.messages):
            end = min((e for e in entries if e > i), default=None)
            above = someone_above if end is None else False
            if i in entries or not (
                above or any(i < t and (end is None or t < end) for t in theirs)
            ):
                kept.append(i)
        nearest = min(entries, default=edge.above)
        said = min((int(r[0]) for r in rows if r[2]), default=edge.said)
        return Edge(low, someone_below, unsure_below, nearest, said, keep), kept

    def _may_be_remembered(self, channel_id: int, messages: Sequence[Message]) -> list[int]:
        """Inside a write: which of these can be the place where reading goes on. Entries, because
        whoever removes one moves that place; and bots', whose authors don't leave. Of any other
        message the ID would stay behind when its author leaves: nothing stored says whose it is."""
        left = self._left_before_writing(messages)
        return [
            m.id
            for m in messages
            if m.id not in left
            and (m.author.is_bot or m.author.webhook or self._is_entry(channel_id, m.id))
        ]

    def _is_entry(self, channel_id: int, message_id: int | None) -> bool:
        row = self._execute(
            "SELECT EXISTS (SELECT 1 FROM messages WHERE channel_id = %s AND message_id = %s)"
            " OR EXISTS (SELECT 1 FROM redactions WHERE channel_id = %s AND message_id = %s)",
            (channel_id, message_id, channel_id, message_id),
        ).fetchone()
        return bool(row and row[0])

    def _none_is_left(self, channel_id: int, low: int | None, high: int | None) -> bool:
        """``high`` was an entry, and now there is none from ``low`` up to it."""
        if low is None or high is None:
            return False
        row = self._execute(
            "SELECT EXISTS (SELECT 1 FROM messages"
            " WHERE channel_id = %s AND message_id BETWEEN %s AND %s)"
            " OR EXISTS (SELECT 1 FROM redactions"
            " WHERE channel_id = %s AND message_id BETWEEN %s AND %s)",
            (channel_id, low, high, channel_id, low, high),
        ).fetchone()
        return not (row and row[0])

    def _entry_before(self, channel_id: int, message_id: int) -> int:
        row = self._execute("SELECT entry_before(%s, %s)", (channel_id, message_id)).fetchone()
        return int(row[0]) if row else 0

    def places(self, channel_id: int) -> list[int]:
        """After which entries somebody who left wrote something; 0: before the first one."""
        return [
            int(r[0])
            for r in self._execute(
                "SELECT after_id FROM someone_wrote WHERE channel_id = %s ORDER BY after_id",
                (channel_id,),
            )
        ]

    def _file_meta(self, att: Attachment, when: datetime) -> dict[str, str | None]:
        """What is sealed of a file's description: both can be the member's words, with mentions."""
        leavers = self._leavers()

        def clean(text: str) -> str:
            return _forget(pseudonymize_text(self.keyring, text), leavers, when)

        return {
            "filename": clean(att.filename),
            "description": None if att.description is None else clean(att.description),
        }

    # ---------- messages ----------

    def _removed(self, message_id: int) -> bool:
        row = self._execute(
            "SELECT EXISTS (SELECT 1 FROM redactions WHERE message_id = %s)"
            " OR EXISTS (SELECT 1 FROM early_deletions WHERE message_id = %s)"
            " OR EXISTS (SELECT 1 FROM rights.deleted_messages WHERE message_id = %s)",
            (message_id, message_id, message_id),
        ).fetchone()
        return bool(row and row[0])

    def save_message(
        self,
        msg: Message,
        source: str,
        attachment_data: dict[int, bytes] | None = None,
        content_known: bool = False,
        read_at: datetime | None = None,
    ) -> bool:
        """Store a message with its attachments; return whether anything was stored.

        Not stored: bots and webhooks (by default), removed messages (including a deletion seen
        early), messages of a deleted channel or past its retention, new ones in a channel off the
        list, and versions no newer than the one in the store. A newer version replaces the text, so
        an edit is stored with this, too.

        Nor messages of a member who left, or wrote them before they came back. From an event, a
        placeholder is stored instead; whoever reads pages settles the placeholders page by page.

        ``content_known``: the caller made sure that the bot could see the content when it got this
        version. Without that a blank message isn't stored, and replaces nothing.

        ``read_at`` as in :meth:`note_refused`; None for an event, which may have waited in the
        queue. If the message was refused and that isn't certainly over, it is stored but hidden,
        and Discord is to be asked for it: this version may be the older one.

        Raises :class:`ChannelNotStoredError` when the channel has to be saved first.
        """
        if source not in ("backfill", "live"):
            raise ValueError("source is 'backfill' or 'live'")
        if self._is_unwanted_bot(msg.author):
            return False
        with self._write_files() as written:
            return self._save_message(msg, source, attachment_data, content_known, read_at, written)

    def _save_message(
        self,
        msg: Message,
        source: str,
        attachment_data: dict[int, bytes] | None,
        content_known: bool,
        read_at: datetime | None,
        written: list[str],
    ) -> bool:
        """Inside the write. ``written`` takes the files put on the volume."""
        self._lock_mentions()
        # Whoever it answers can't leave meanwhile: the reply would keep the ID of their message.
        # Both locks in one order, as every write takes them.
        answered = msg.reply_to_author_id
        if answered is None and msg.reply_to_id is not None:
            answered = self.author_of(msg.reply_to_id)
        for member in sorted({msg.author.id} | ({answered} if answered else set())):
            self._lock_member(member, exclusive=False)
        admitted = self._admit(msg.author)
        self._lock_message(msg.id)
        if not admitted or self._written_before_return(msg.author.id, msg.created_at):
            if self._is_known_channel(msg.channel_id):
                self._execute("SELECT lock_replies(%s)", ([msg.id],))
                if read_at is None:
                    self._place(msg.channel_id, [msg])
                self._execute("SELECT lock_places()")
                self._execute("SELECT forget_ids(%s)", ([msg.id],))
            return False
        if self._removed(msg.id):
            self._settle_early_deletion(msg)
            return False
        unseen = msg.is_blank and not content_known
        if not self._takes(msg.channel_id, msg.id, msg.created_at):
            if not unseen:
                self._hide_if_replaced(msg, read_at)
            return False
        if unseen:
            return False
        payload = self._payload(msg)
        key = self._author_key(msg.author)
        row = self._execute(
            "INSERT INTO messages (message_id, channel_id, author_id, created_at, kind,"
            " reply_to_id, pinned, capture_source, edited_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (message_id) DO NOTHING RETURNING message_id",
            (
                msg.id,
                msg.channel_id,
                msg.author.id,
                msg.created_at,
                msg.kind,
                self._reply_to(msg),
                msg.pinned,
                source,
                msg.edited_at,
            ),
        ).fetchone()
        if row is None:
            newer = self._store_newer_version(msg, key, payload, attachment_data, written)
            if newer:
                self._understood([msg.id], read_at)
                self._ask_if_refused(msg.channel_id, msg.id)
            return newer
        self._seal_revision(msg.id, 0, None, key, payload)
        for att in msg.attachments:
            data = (attachment_data or {}).get(att.id)
            self._insert_attachment(msg.id, att, key, data, written)
        self._understood([msg.id], read_at)
        self._ask_if_refused(msg.channel_id, msg.id)
        return True

    def _is_known_channel(self, channel_id: int) -> bool:
        row = self._execute(
            "SELECT 1 FROM channels WHERE channel_id = %s", (channel_id,)
        ).fetchone()
        return row is not None

    def _payload(self, msg: Message) -> dict[str, Any]:
        """What is sealed: others only by pseudonym, and those who left not at all."""
        payload = pseudonymize(self.keyring, msg.payload())
        text = json.dumps(payload, ensure_ascii=False)
        if not payload["mentions"] and not _KEPT_MENTION.search(text):
            return payload
        return dict(json.loads(_forget(text, self._leavers(), msg.created_at)))

    def _reply_to(self, msg: Message) -> int | None:
        """The ID of the message this one answers, if the archive has it or has a record of it, or
        can still take it: reading goes backwards, so an answer often comes first. Not if it is of
        somebody who left. Of any other message nothing would say later that the ID is theirs."""
        if msg.reply_to_id is None:
            return None
        known = self._is_entry(msg.channel_id, msg.reply_to_id)
        if msg.reply_to_author_id is None:
            return msg.reply_to_id if known else None
        answered = replace(
            msg,
            id=msg.reply_to_id,
            author=Author(msg.reply_to_author_id),
            created_at=snowflake_time(msg.reply_to_id),
        )
        if self._left_before_writing([answered]):
            return None
        if known or (
            not self._removed(answered.id)
            and self._takes(msg.channel_id, answered.id, answered.created_at)
        ):
            return answered.id
        return None

    def _hide_if_replaced(self, msg: Message, read_at: datetime | None) -> None:
        """This version isn't stored, because the message is past its retention or its channel was
        deleted. If an older one still is, it is out of date until it is removed. Noted as refused
        now, so the page this came from doesn't take it back. No check could change that."""
        if msg.edited_at is None:
            return
        older = self._execute(
            "SELECT 1 FROM messages WHERE message_id = %s AND author_id = %s"
            " AND (edited_at IS NULL OR edited_at < %s)",
            (msg.id, msg.author.id, msg.edited_at),
        ).fetchone()
        if older is not None:
            self._refuse(msg.channel_id, msg.id, Cause.NOT_WRITTEN, read_at)

    def _store_newer_version(
        self,
        msg: Message,
        key: tuple[str, bytes],
        payload: dict[str, Any],
        attachment_data: dict[int, bytes] | None,
        written: list[str],
    ) -> bool:
        """The message is stored already; replace its text if this version was edited later."""
        row = self._execute(
            "SELECT author_id, edited_at FROM messages WHERE message_id = %s FOR UPDATE", (msg.id,)
        ).fetchone()
        if (
            row is None
            or int(row[0]) != msg.author.id
            or msg.edited_at is None
            or (row[1] is not None and msg.edited_at <= row[1])
        ):
            return False
        self._record_edit(msg.id, msg.edited_at, key, payload, {a.id for a in msg.attachments})
        have = {
            int(r[0])
            for r in self._execute(
                "SELECT attachment_id FROM attachments WHERE message_id = %s", (msg.id,)
            )
        }
        for att in msg.attachments:
            if att.id not in have:
                self._insert_attachment(
                    msg.id, att, key, (attachment_data or {}).get(att.id), written
                )
        return True

    def _settle_early_deletion(self, msg: Message) -> None:
        """A message deleted before it was stored: its early marker becomes a redaction record."""
        row = self._execute(
            "DELETE FROM early_deletions WHERE message_id = %s RETURNING reason", (msg.id,)
        ).fetchone()
        if row is not None:
            self._execute(
                "INSERT INTO redactions (message_id, channel_id, created_at, reason)"
                " VALUES (%s, %s, %s, %s) ON CONFLICT (message_id) DO NOTHING",
                (msg.id, msg.channel_id, msg.created_at, row[0]),
            )

    def _file_fits(self, data: bytes, size: int | None) -> bool:
        return len(data) <= self.policy.max_attachment_bytes and size in (None, len(data))

    def _put(self, sealed: bytes) -> tuple[str, bytes]:
        try:
            return self.blobs.put(sealed)
        except OSError as exc:  # its text can name paths; the number says enough (28: disk full)
            raise StoreError(f"the file volume refused a file (error {exc.errno})") from None

    def files_missing(
        self, channel_id: int, after: int = 0, limit: int = 100
    ) -> list[tuple[int, int]]:
        """(message ID, attachment ID) of files to ask for now, in attachment order from ``after``:
        not fetched yet, or due for another try, or too large under a smaller cap than today's."""
        cap = self.policy.max_attachment_bytes
        return [
            (int(r[0]), int(r[1]))
            for r in self._execute(
                "SELECT a.message_id, a.attachment_id FROM attachments a"
                " JOIN messages m USING (message_id)"
                " WHERE m.channel_id = %s AND a.attachment_id > %s"
                " AND coalesce(a.size_bytes, 0) <= %s"
                " AND NOT is_outdated(m.message_id)"
                " AND ((a.fetch_state = 'waiting' AND coalesce(a.fetch_next_at, now()) <= now())"
                " OR (a.fetch_state = 'too_large' AND a.fetch_cap < %s))"
                " ORDER BY a.attachment_id LIMIT %s",
                (channel_id, after, cap, cap, limit),
            )
        ]

    def author_of(self, message_id: int) -> int | None:
        row = self._execute(
            "SELECT author_id FROM messages WHERE message_id = %s", (message_id,)
        ).fetchone()
        return int(row[0]) if row else None

    def file_failed(self, attachment_id: int, problem: FileProblem) -> None:
        """Note why a file isn't stored, and when to ask again: later each time, then not at all.
        A deleted file is never asked for again."""
        with self._write():
            row = self._execute(
                "SELECT fetch_tries FROM attachments WHERE attachment_id = %s"
                " AND fetch_state <> 'stored' FOR UPDATE",
                (attachment_id,),
            ).fetchone()
            if row is None:
                return
            tries, wait, cap = int(row[0]) + 1, None, None
            if problem is FileProblem.DELETED:
                state = "gone"
            elif problem is FileProblem.TOO_LARGE:
                state, cap = "too_large", self.policy.max_attachment_bytes
            elif tries > len(FILE_WAITS):
                state = "given_up"
            else:
                state, wait = "waiting", FILE_WAITS[tries - 1]
            self._execute(
                "UPDATE attachments SET fetch_state = %s, fetch_reason = %s, fetch_tries = %s,"
                " fetch_next_at = now() + %s, fetch_cap = %s WHERE attachment_id = %s",
                (state, problem.value, tries, wait, cap, attachment_id),
            )

    def retry_files(self, channel_id: int) -> int:
        """The operator asks again for the files that were given up; return how many."""
        with self._write():
            return self._execute(
                "UPDATE attachments a SET fetch_state = 'waiting', fetch_tries = 0,"
                " fetch_next_at = NULL FROM messages m WHERE m.message_id = a.message_id"
                " AND m.channel_id = %s AND a.fetch_state IN ('waiting', 'given_up')",
                (channel_id,),
            ).rowcount

    def file_counts(self) -> dict[str, int]:
        """How many files aren't stored, by state. Those of outdated messages aren't asked for."""
        return {
            str(r[0]): int(r[1])
            for r in self._execute(
                "SELECT fetch_state, count(*) FROM attachments WHERE fetch_state <> 'stored'"
                " AND NOT is_outdated(message_id)"
                " GROUP BY fetch_state ORDER BY fetch_state"
            )
        }

    def attach_file(self, message_id: int, attachment_id: int, data: bytes) -> bool:
        """Store the bytes of a file whose metadata is stored already; return whether they were.

        Refused for excluded members, removed or outdated messages, a file that is removed or stored
        already, and bytes that are too large or not the size Discord reported.
        """
        found = self._execute(
            "SELECT m.author_id, w.is_bot FROM messages m JOIN authors w USING (author_id)"
            " WHERE m.message_id = %s",
            (message_id,),
        ).fetchone()
        if found is None:
            return False
        author = Author(int(found[0]), is_bot=bool(found[1]))
        with self._write_files() as written:
            if not self._admit(author):
                return False
            self._lock_message(message_id)
            row = self._execute(
                "SELECT size_bytes FROM attachments WHERE attachment_id = %s AND message_id = %s"
                " AND blob_path IS NULL AND NOT is_outdated(message_id) FOR UPDATE",
                (attachment_id, message_id),
            ).fetchone()
            if row is None or not self._file_fits(data, row[0]):
                return False
            key_id, data_key = self._author_key(author)
            path, digest = self._put(
                crypto.seal(data_key, data, f"attachment:{attachment_id}:blob".encode())
            )
            written.append(path)
            self._execute(
                "UPDATE attachments SET key_id = %s, blob_path = %s, blob_sha256 = %s,"
                " fetched_at = now(), fetch_state = 'stored', fetch_reason = NULL,"
                " fetch_next_at = NULL, fetch_cap = NULL WHERE attachment_id = %s",
                (key_id, path, digest, attachment_id),
            )
        return True

    def _insert_attachment(
        self,
        message_id: int,
        att: Attachment,
        key: tuple[str, bytes],
        data: bytes | None,
        written: list[str],
    ) -> None:
        if data is not None and not self._file_fits(data, att.size):
            data = None  # too large, or not the size Discord reported (a cut-off download)
        meta = crypto.seal(
            key[1],
            _json(self._file_meta(att, snowflake_time(message_id))),
            f"attachment:{att.id}:meta".encode(),
        )
        cap = self.policy.max_attachment_bytes
        large = att.size is not None and att.size > cap
        path: str | None = None
        digest: bytes | None = None
        if data is not None:
            path, digest = self._put(
                crypto.seal(key[1], data, f"attachment:{att.id}:blob".encode())
            )
            written.append(path)
        row = self._execute(
            "INSERT INTO attachments (attachment_id, message_id, key_id, sealed_meta, content_type,"
            " size_bytes, width, height, blob_path, blob_sha256, fetched_at, fetch_state,"
            " fetch_reason, fetch_cap)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (attachment_id) DO NOTHING RETURNING attachment_id",
            (
                att.id,
                message_id,
                key[0],
                meta,
                att.content_type,
                att.size,
                att.width,
                att.height,
                path,
                digest,
                datetime.now(UTC) if path else None,
                "stored" if path else "too_large" if large else "waiting",
                "too_large" if large and not path else None,
                cap if large and not path else None,
            ),
        ).fetchone()
        if row is None and path is not None:  # already stored: the new file isn't needed
            self._execute(
                "INSERT INTO blob_garbage (blob_path) VALUES (%s) ON CONFLICT DO NOTHING", (path,)
            )

    def delete_message(
        self, message_id: int, channel_id: int, reason: str = "deleted_on_discord"
    ) -> bool:
        """Replace a message with a content-free redaction record and remove its files.

        A message not stored yet gets an early marker instead, so a backfill page in flight can't
        store it afterwards. The thread started from it loses its name, as with every way a message
        goes. Returns whether a stored message was removed.
        """
        with self._write():
            self._lock_message(message_id)
            existed = self._execute(
                "SELECT EXISTS (SELECT 1 FROM messages WHERE message_id = %s)", (message_id,)
            ).fetchone()
            paths = [
                str(r[0])
                for r in self._execute("SELECT * FROM redact_message(%s, %s)", (message_id, reason))
            ]
            was_stored = bool(existed and existed[0])
            if not was_stored:
                self._execute(
                    "INSERT INTO early_deletions (message_id, channel_id, reason)"
                    " SELECT %s, %s, %s WHERE NOT EXISTS"
                    " (SELECT 1 FROM redactions WHERE message_id = %s)"
                    " ON CONFLICT DO NOTHING",
                    (message_id, channel_id, reason, message_id),
                )
        self.sweep(paths)
        return was_stored

    def delete_on_request(self, message_id: int, reason: str) -> bool:
        """Remove a message that stays on Discord, because its member asked for that
        (``member_request``) or a moderator did (``moderator``). Its ID stays on a list in the
        rights schema, so neither a restore nor a later backfill brings it back. The thread started
        from it loses its name. Returns whether it was stored; if not, it never will be."""
        with self._write():
            self._lock_message(message_id)
            stored = self._is_stored(message_id)
            self._execute(
                "INSERT INTO rights.deleted_messages (message_id, reason) VALUES (%s, %s)"
                " ON CONFLICT DO NOTHING",
                (message_id, reason),
            )
            paths = [
                str(r[0])
                for r in self._execute("SELECT * FROM redact_message(%s, %s)", (message_id, reason))
            ]
            self._execute("DELETE FROM refused_messages WHERE message_id = %s", (message_id,))
        self.sweep(paths)
        return stored

    def delete_messages(
        self, message_ids: list[int], channel_id: int, reason: str = "deleted_on_discord"
    ) -> int:
        """Bulk delete; return how many stored messages were replaced by redaction records."""
        return sum(self.delete_message(mid, channel_id, reason) for mid in message_ids)

    def save_profile(self, author: Author, captured_at: datetime | None = None) -> bool:
        """Store a sealed snapshot of a member's names and avatar hash."""
        if self.is_excluded(author.id):
            return False
        when = (captured_at or datetime.now(UTC)).astimezone(UTC)
        with self._write():
            if not self._admit(author):
                return False
            key = self._author_key(author)
            sealed = crypto.seal(
                key[1], _json(author.profile()), f"profile:{author.id}:{_ad_time(when)}".encode()
            )
            self._execute(
                "INSERT INTO author_profiles (author_id, captured_at, key_id, sealed)"
                " VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (author.id, when, key[0], sealed),
            )
        return True

    # ---------- files ----------

    def sweep(self, paths: list[str] | None = None) -> int:
        """Delete queued files that no row references; return how many were removed.

        With ``paths``, only those (right after a commit); without, the whole queue (periodically).
        A file that can't be removed stays queued for the next sweep.
        """
        if paths is not None and not paths:
            return 0
        if paths is None:  # the periodic run: an idle writer notices who left elsewhere
            seen = self._execute(
                "SELECT count(*) FROM keystore.author_keys WHERE destroyed_at IS NOT NULL"
            ).fetchone()
            self._notice_leaving(int(seen[0]) if seen else 0)
        rows = self._execute(
            "SELECT g.blob_path FROM blob_garbage g"
            " WHERE (%s::text[] IS NULL OR g.blob_path = ANY(%s::text[]))"
            " AND NOT EXISTS (SELECT 1 FROM attachments a WHERE a.blob_path = g.blob_path)",
            (paths, paths),
        ).fetchall()
        removed = 0
        for (path,) in rows:
            try:
                removed += self.blobs.delete(str(path))
            except OSError:
                continue
            self._execute("DELETE FROM blob_garbage WHERE blob_path = %s", (path,))
        return removed

    def sweep_orphans(self, grace: timedelta = ORPHAN_GRACE, allow_all: bool = False) -> int:
        """Delete files no row references that are older than ``grace`` (left by a failed write
        or a crash around a commit); return how many.

        Refuses when not one file is referenced but there are files to delete: that looks like an
        empty or wrong database beside a full volume. ``allow_all`` overrides it.
        """
        referenced = {
            str(r[0])
            for r in self._execute("SELECT blob_path FROM attachments WHERE blob_path IS NOT NULL")
        }
        queued = {str(r[0]) for r in self._execute("SELECT blob_path FROM blob_garbage")}
        if not referenced and not allow_all and self.blobs.unreferenced(queued, grace):
            raise SweepRefusedError("no file is recorded, but the volume holds files; not swept")
        return self.blobs.sweep_unreferenced(referenced | queued, grace)

    def expire_early(self, kept: timedelta = EARLY_KEPT) -> int:
        """Forget early markers whose message never came; return how many. Only between two pages,
        and with no event older than ``kept`` waiting: either could still bring the message."""
        with self._write():
            return self._execute(
                "DELETE FROM early_deletions WHERE message_id IN (SELECT message_id"
                " FROM early_deletions WHERE seen_at < now() - %s ORDER BY message_id FOR UPDATE)",
                (kept,),
            ).rowcount

    # ---------- reading back (renderer, tests) ----------

    def read_message(self, message_id: int) -> dict[str, Any] | None:
        """The latest revision's content, opened with the author's key; None if the message is gone.

        ``{"withheld": True}`` and the reason if it mustn't be shown now: ``until_understood`` if it
        has a newer version nobody understands, and ``until_checked`` if it was restored from a
        backup and not compared with Discord since
        (:meth:`icearchive.store.checks.Checks.restored`).
        """
        row = self._execute(
            "SELECT r.revision, r.sealed, k.key_id::text, k.wrapped_key,"
            " is_outdated(m.message_id), is_hidden(m.message_id), m.created_at"
            " FROM messages m JOIN message_revisions r USING (message_id)"
            " JOIN keystore.author_keys k USING (key_id)"
            " WHERE m.message_id = %s ORDER BY r.revision DESC LIMIT 1",
            (message_id,),
        ).fetchone()
        if row is None:
            return None
        if row[4]:
            return {"withheld": True, "until_understood": True}
        if row[5]:
            return {"withheld": True, "until_checked": True}
        opened = crypto.open_sealed(
            self._open(str(row[2]), row[3]),
            bytes(row[1]),
            f"message:{message_id}:{row[0]}".encode(),
        )
        text = _forget(opened.decode(), self._leavers(), row[6])
        return dict(json.loads(text), revision=row[0])

    def revisions(self, message_id: int) -> int:
        row = self._execute(
            "SELECT count(*) FROM message_revisions WHERE message_id = %s", (message_id,)
        ).fetchone()
        return int(row[0]) if row else 0

    def read_attachment(self, attachment_id: int) -> bytes | None:
        row = self._execute(
            "SELECT a.blob_path, k.key_id::text, k.wrapped_key, is_hidden(a.message_id)"
            " FROM attachments a"
            " JOIN keystore.author_keys k USING (key_id) WHERE a.attachment_id = %s",
            (attachment_id,),
        ).fetchone()
        if row is None or row[0] is None or row[3]:
            return None  # an edit may have been about the file
        return crypto.open_sealed(
            self._open(str(row[1]), row[2]),
            self.blobs.get(str(row[0])),
            f"attachment:{attachment_id}:blob".encode(),
        )

    def read_profile(self, author_id: int) -> dict[str, Any] | None:
        row = self._execute(
            "SELECT p.captured_at, p.sealed, k.key_id::text, k.wrapped_key FROM author_profiles p"
            " JOIN keystore.author_keys k USING (key_id) WHERE p.author_id = %s"
            " ORDER BY p.captured_at DESC LIMIT 1",
            (author_id,),
        ).fetchone()
        if row is None:
            return None
        opened = crypto.open_sealed(
            self._open(str(row[2]), row[3]),
            bytes(row[1]),
            f"profile:{author_id}:{_ad_time(row[0])}".encode(),
        )
        return dict(json.loads(opened))
