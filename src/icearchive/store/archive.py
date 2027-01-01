"""Writing captured messages into the raw store, members' rights first.

Every write goes through :class:`Archive`:

* **Exclusions first, checked under a lock.** Each write locks the member (shared) inside its
  transaction and checks the erasure and opt-out lists there; an opt-out or erasure takes the lock
  exclusively. A write that starts after an opt-out stores nothing of that member.
* **A removed message stays removed.** Each message is locked by ID while it is stored or deleted. A
  deletion that arrives before its message is stored leaves a content-free early marker, and a
  database trigger refuses to store a message with a redaction record or an early marker.
* **An edit is stored like a message.** If a wish keeps it out before its message is stored, the ID
  is noted: an older page may still bring the words it replaced.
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
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, LiteralString, cast

import psycopg

from icearchive import crypto
from icearchive.model import Attachment, Author, Channel, Message
from icearchive.policy import CapturePolicy
from icearchive.store.blobs import BlobStore

if TYPE_CHECKING:
    from icearchive.config import CryptoSettings

DISCORD_EPOCH_MS = 1_420_070_400_000
_MEMBER_LOCK = 0x1CEA_0001
_READER_LOCK = 0x1CEA_0003  # 0x1CEA_0002 is a message's, in SQL (lock_message)
LOCK_TIMEOUT = "10s"  # waiting for another writer
TRANSACTION_TIMEOUT = "5min"  # a whole write; must stay well below ORPHAN_GRACE
ORPHAN_GRACE = timedelta(hours=1)
EARLY_KEPT = timedelta(hours=24)  # far longer than a history page or an event can be on its way
# Asked right after an event, Discord may still answer with the state before it. An assumption,
# until the test server says how long.
ANSWERS_LAG = timedelta(seconds=5)
MANY_QUESTIONS = 20  # more messages of one channel to ask for one by one: check it instead
# How much longer than the backups a mark stays. A day each for: a redaction record that holds only
# the day (after an erasure); a backup service that cleans up once a day; the time a dump and its
# upload take, because a backup shows the data as it was when the dump began.
BACKUP_MARGIN = timedelta(days=3)
_BATCH = 500  # messages removed per transaction; each costs a lock
_RETRYABLE = {"55P03", "40P01", "40001"}  # lock timeout, deadlock, conflict
_PEPPER_CHECK = b"icearchive:pepper-check:v1"
_RESTORE_RIGHTS = "restore the newest rights backup (the `rights` schema) before capture"
_USER_MENTION = re.compile(r"<@!?(\d{15,21})>")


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
    WISH = "wish"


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
        """A keyed pseudonym for a mentioned member, unlike the exclusion-list hash. Once the
        member is erased, nothing in the store maps it back to a person."""
        return hmac.new(
            self.pepper, b"mention:" + str(author_id).encode("ascii"), hashlib.sha256
        ).hexdigest()[:32]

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
class Cursor:
    """How far a channel's capture has come. IDs of messages seen, not necessarily stored."""

    oldest: int | None = None  # the backfill continues before this one
    newest: int | None = None  # catching up after a gap starts after this one
    backfill_done: bool = False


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


def _int32(value: int) -> int:
    v = (value ^ (value >> 32)) & 0xFFFFFFFF
    return v - (1 << 32) if v >= 1 << 31 else v


def _ad_time(when: datetime) -> str:
    """A time as bound into associated data: UTC, microseconds, whatever the session's zone."""
    return when.astimezone(UTC).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class MemberState:
    erased: bool
    out_since: datetime | None  # in UTC, without a zone; None: not opted out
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
        self._erasures_seen: int | None = None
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
        check values are missing but the store isn't new: the exclusion lists hold entries, or the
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
            listed = conn.execute(
                "SELECT (SELECT count(*) FROM rights.erasures)"
                " + (SELECT count(*) FROM rights.opt_outs)"
            ).fetchone()
            if listed and listed[0]:
                raise RightsNotReadyError(
                    f"exclusion lists exist without check values; {_RESTORE_RIGHTS}"
                )
            used = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM authors) OR EXISTS (SELECT 1 FROM messages)"
                " OR EXISTS (SELECT 1 FROM redactions)"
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
        """True if the member was erased or opted out."""
        h = self.keyring.author_hash(author_id)
        row = self._execute(
            "SELECT EXISTS (SELECT 1 FROM rights.erasures WHERE author_hash = %s)"
            " OR EXISTS (SELECT 1 FROM rights.opt_outs WHERE author_hash = %s),"
            " (SELECT count(*) FROM rights.erasures)",
            (h, h),
        ).fetchone()
        assert row is not None  # noqa: S101 (a SELECT without FROM always has a row)
        self._notice_erasures(int(row[1]))
        return bool(row[0])

    def _notice_erasures(self, count: int) -> None:
        """Forget every cached key once anyone was erased, here or by another process."""
        if count != self._erasures_seen:
            self._keys.clear()
            self._erasures_seen = count

    def _written_while_out(self, author_id: int, *times: datetime | None) -> bool:
        """Whether any of these times lies in an opt-out of the member that has ended."""
        row = self._execute(
            "SELECT EXISTS (SELECT 1 FROM rights.opt_out_periods,"
            " unnest(%s::timestamptz[]) AS t(at) WHERE author_hash = %s"
            " AND t.at BETWEEN opted_out_at AND opted_in_at)",
            ([t for t in times if t is not None], self.keyring.author_hash(author_id)),
        ).fetchone()
        return bool(row and row[0])

    def opt_out(self, author_id: int) -> None:
        """Stop archiving a member from now on. Waits for their writes already in flight."""
        with self._write():
            self._lock_member(author_id, exclusive=True)
            self._execute(
                "INSERT INTO rights.opt_outs (author_hash) VALUES (%s) ON CONFLICT DO NOTHING",
                (self.keyring.author_hash(author_id),),
            )
        self._keys.pop(author_id, None)

    def opt_in(self, author_id: int) -> None:
        """Archive a member again from now on (an opt-out can be undone; an erasure can't). What
        they wrote while they were out is never read later."""
        with self._write():
            self._lock_member(author_id, exclusive=True)
            self._execute(
                "INSERT INTO rights.opt_out_periods (author_hash, opted_out_at, opted_in_at)"
                " SELECT author_hash, opted_out_at, now() FROM rights.opt_outs"
                " WHERE author_hash = %s ON CONFLICT DO NOTHING",
                (self.keyring.author_hash(author_id),),
            )
            self._execute(
                "DELETE FROM rights.opt_outs WHERE author_hash = %s",
                (self.keyring.author_hash(author_id),),
            )

    def member(self, author_id: int) -> MemberState:
        """What the operator needs to see before acting on a member's request."""
        digest = self.keyring.author_hash(author_id)
        row = self._execute(
            "SELECT EXISTS (SELECT 1 FROM rights.erasures WHERE author_hash = %s),"
            " (SELECT opted_out_at AT TIME ZONE 'UTC' FROM rights.opt_outs WHERE author_hash = %s),"
            " count(*), (min(created_at) AT TIME ZONE 'UTC')::date,"
            " (max(created_at) AT TIME ZONE 'UTC')::date,"
            " (SELECT count(*) FROM attachments a JOIN messages m USING (message_id)"
            " WHERE m.author_id = %s AND a.blob_path IS NOT NULL)"
            " FROM messages WHERE author_id = %s",
            (digest, digest, author_id, author_id),
        ).fetchone()
        if row is None:  # can't be: a count always answers
            raise StoreError("the database gave no answer")
        return MemberState(bool(row[0]), row[1], int(row[2]), row[3], row[4], int(row[5]))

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

    def erase(self, author_id: int) -> int:
        """Erase a member (``erase_author``), serialized with their writes; return files removed."""
        with self._write():
            self._lock_member(author_id, exclusive=True)
            self._execute(
                "DELETE FROM rights.withheld w USING messages m"
                " WHERE m.message_id = w.message_id AND m.author_id = %s",
                (author_id,),
            )
            paths = [
                str(r[0])
                for r in self._execute(
                    "SELECT * FROM erase_author(%s, %s)",
                    (author_id, self.keyring.author_hash(author_id)),
                )
            ]
            self._execute(
                "DELETE FROM rights.opt_out_periods WHERE author_hash = %s",
                (self.keyring.author_hash(author_id),),
            )
        self._keys.pop(author_id, None)
        return self.sweep(paths)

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
        hidings: int | None = None,
    ) -> ChannelSaved:
        """Record a channel or thread; return what was done. ``archived`` (on the admin's list)
        changes only when given; a new one starts unlisted.

        ``listing`` comes with ``archived=True``, from a run that saw the channel listed. If it had
        been off the list since an earlier run, the time in between becomes a :class:`Gap`, in this
        same transaction: a stop can't leave the one without the other.

        ``hidings``: what :meth:`name_hidings` said of this thread (0 if nothing) **before** Discord
        was asked for the list. If its name was hidden since, the list may hold the very words, so
        the name is ignored. None: the name was read just now.

        Nothing is stored for a deleted channel, nor for a thread whose channel is deleted or isn't
        stored: save the channel first.

        A thread's name is its starter's words: it is sealed with their key, and left out when

        * they aren't known as a person yet: a bot's thread can be named after a member ("help-…"),
          and nothing would remove that with the member's data. Save the thread again once
          something of theirs is stored;
        * they were erased or opted out;
        * the words of the message it was started from were redacted, or that message was deleted,
          or its member erased: a thread often has the message's words as its name;
        * the thread is private, or not known to be public, and isn't listed;
        * it was renamed since they opted out;
        * it was started during an opt-out of theirs, or in a gap: it is what they wrote then;
        * the thread is older than its channel's retention.

        Books show a thread without a name under a neutral one.
        """
        with self._write():
            if archived is False:
                self._note_unlisting(channel.id)
            if not channel.is_thread:
                if not self._note_listing(channel.id, listing):
                    return ChannelSaved.TIME_NOT_LATER
                return self._store_channel(channel, channel.name, archived, listing=listing)
            author = self._thread_owner(channel.owner_id)  # locks the member before any row
            # A thread has the ID of the message it was started from. That message must not be
            # marked just now: one of the two would miss the other.
            self._lock_message(channel.id)
            parent = self._execute(
                "SELECT deleted_at IS NOT NULL, retention_days FROM channels"
                " WHERE channel_id = %s FOR KEY SHARE",
                (channel.parent_id,),
            ).fetchone()
            if parent is None:
                return ChannelSaved.PARENT_NOT_STORED
            if parent[0]:
                return ChannelSaved.DELETED
            if not self._note_listing(channel.id, listing):
                return ChannelSaved.TIME_NOT_LATER
            stored = self._execute(
                "SELECT archived, retention_days, listed_itself FROM channels"
                " WHERE channel_id = %s FOR NO KEY UPDATE",
                (channel.id,),
            ).fetchone()
            nameless = self._execute(
                "SELECT is_nameless(%s, %s)", (channel.id, channel.parent_id)
            ).fetchone()
            if nameless and nameless[0]:
                return self._store_channel(channel, None, archived, drop_name=True, listing=listing)
            itself = listing.itself if listing else bool(stored and stored[2])
            started = snowflake_time(channel.id)
            listed = archived if archived is not None else bool(stored and stored[0])
            cutoff = _cutoff(parent[1], stored[1] if stored else None)
            expired = cutoff is not None and started < cutoff
            renamed = self._is_renamed(channel)
            late = hidings is not None and self._hidings(channel.id) > hidings
            # Like an edit: the new name isn't kept, and the old one goes. Saving the thread after
            # the opt-in brings the new one. (A stored name that can't be read goes as well.)
            while_out = (
                renamed is not False
                and channel.owner_id is not None
                and self.is_excluded(channel.owner_id)
            )
            if expired or while_out or (channel.private is not False and not listed):
                return self._store_channel(
                    channel,
                    None,
                    archived,
                    drop_name=True,
                    renamed=bool(renamed) and not late,
                    listing=listing,
                )
            if (
                late
                or author is None
                or self._written_while_out(author.id, started)
                or self._in_gap(channel.id, None if itself else channel.parent_id, started)
            ):
                return self._store_channel(channel, None, archived, listing=listing)
            try:
                key_id, data_key = self._author_key(author)
            except crypto.CryptoError:  # a damaged key costs the name, not the thread
                return self._store_channel(channel, None, archived, listing=listing)
            sealed = crypto.seal(
                data_key,
                pseudonymize_text(self.keyring, channel.name).encode(),
                f"channel:{channel.id}:name".encode(),
            )
            return self._store_channel(
                channel,
                None,
                archived,
                (author.id, key_id, sealed),
                renamed=bool(renamed),
                listing=listing,
            )

    def name_hidings(self) -> dict[int, int]:
        """How often each thread's name was hidden, for :meth:`save_channel`. The archive and the
        rights schema can come from different backups, so the higher count."""
        return {
            int(r[0]): int(r[1])
            for r in self._execute(
                "SELECT thread_id, max(hidings) FROM (SELECT thread_id, hidings"
                " FROM rights.hidden_names UNION ALL SELECT channel_id, name_hidings FROM channels"
                " WHERE name_hidings > 0) AS known GROUP BY thread_id"
            )
        }

    def _hidings(self, thread_id: int) -> int:
        row = self._execute(
            "SELECT greatest(0, (SELECT hidings FROM rights.hidden_names WHERE thread_id = %s),"
            " (SELECT name_hidings FROM channels WHERE channel_id = %s))",
            (thread_id, thread_id),
        ).fetchone()
        return int(row[0]) if row else 0

    def _hide_thread_name(self, message_id: int) -> None:
        """Inside a write, with the message locked: its words were redacted, or it was deleted, so
        the thread started from it loses its name (migration 0012). Not a post in a forum: its title
        is a text of its own."""
        self._execute(
            "UPDATE channels c SET name_hidden = true, name_hidings = c.name_hidings + 1"
            " WHERE c.channel_id = %s AND c.kind = 'thread' AND NOT EXISTS (SELECT 1"
            " FROM channels p WHERE p.channel_id = c.parent_id AND p.kind = 'forum')",
            (message_id,),
        )

    def _is_renamed(self, thread: Channel) -> bool | None:
        """Whether the thread's stored name is another one; None if it can't be read. Hidden or not
        makes no difference here. Without a stored name nobody can tell, so that is no rename."""
        row = self._execute(
            "SELECT c.sealed_name, k.key_id::text, k.wrapped_key FROM channels c"
            " LEFT JOIN keystore.author_keys k ON k.key_id = c.name_key_id"
            " WHERE c.channel_id = %s AND c.sealed_name IS NOT NULL",
            (thread.id,),
        ).fetchone()
        if row is None:
            return False
        if row[1] is None:
            return None
        try:
            name = self._open_name(thread.id, row[0], row[1], row[2])
        except crypto.CryptoError:
            return None
        return name != pseudonymize_text(self.keyring, thread.name)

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
        renamed: bool = False,
        listing: Listing | None = None,
    ) -> ChannelSaved:
        """Write the row. A sealed name already stored stays unless ``drop_name``.

        A thread that may have no name (``is_nameless``) gets none, and the one it will have after
        that begins hidden; so does one whose name was hidden before a restore from a backup that
        doesn't hold it. The trigger drops the name from the new row only, so an update takes it
        from the parameters.
        ``renamed``: the stored name was another one and goes now, so nothing is left to hide."""
        owner, key_id, sealed = sealed_name or (None, None, None)
        row = self._execute(
            "INSERT INTO channels AS c (channel_id, guild_id, parent_id, kind, name, archived,"
            " owner_id, name_key_id, sealed_name, listed_at, listed_itself, private, name_hidden)"
            " VALUES (%s, %s, %s, %s, %s, coalesce(%s, false), %s, %s, %s, %s, %s, %s,"
            " %s AND (EXISTS (SELECT 1 FROM rights.hidden_names WHERE thread_id = %s)"
            " OR is_nameless(%s, %s)))"
            " ON CONFLICT (channel_id) DO UPDATE SET name = EXCLUDED.name,"
            " parent_id = EXCLUDED.parent_id, archived = coalesce(%s, c.archived),"
            " listed_at = greatest(c.listed_at, EXCLUDED.listed_at),"
            " listed_itself = coalesce(%s, c.listed_itself),"
            " private = coalesce(EXCLUDED.private, c.private),"
            " owner_id = CASE WHEN %s THEN NULL ELSE coalesce(EXCLUDED.owner_id, c.owner_id) END,"
            " name_key_id = CASE WHEN %s THEN NULL"
            " ELSE coalesce(%s::uuid, c.name_key_id) END,"
            " sealed_name = CASE WHEN %s THEN NULL"
            " ELSE coalesce(%s::bytea, c.sealed_name) END,"
            " name_hidden = c.name_hidden AND NOT %s"
            " OR c.kind = 'thread' AND is_nameless(c.channel_id, EXCLUDED.parent_id)"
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
                channel.is_thread,
                channel.id,
                channel.id,
                channel.parent_id,
                archived,
                listing.itself if listing else None,
                drop_name,
                drop_name,
                key_id,
                drop_name,
                sealed,
                renamed,
            ),
        ).fetchone()
        return ChannelSaved.DELETED if row is None else ChannelSaved.STORED

    def _note_listing(self, channel_id: int, listing: Listing | None) -> bool:
        """Inside a write, before the row changes: if this puts the channel back on the list, note
        what was missed. The end is rounded up, because the time given is only exact to a second.

        Returns False, with nothing written, if the time isn't later than the one the channel was
        last seen listed at: one of the two is wrong, and the gap would be too."""
        if listing is None:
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

        A thread started from a message has the message's ID, and often its words as a name. None
        while those are redacted, and after that until the thread is renamed: the name stays as it
        is when the message is edited (``name_hidden``, migration 0007). None for good once that
        message was deleted or its member erased. None, too, while the message has a newer version
        nobody understands, but no longer; and after a restore, until the thread was checked.
        """
        row = self._execute(
            "SELECT c.name, c.sealed_name, k.key_id::text, k.wrapped_key FROM channels c"
            " LEFT JOIN keystore.author_keys k ON k.key_id = c.name_key_id"
            " AND NOT c.name_hidden AND NOT is_hidden(c.channel_id)"
            " AND NOT is_nameless(c.channel_id, c.parent_id)"
            " AND NOT is_unchecked(c.channel_id) WHERE c.channel_id = %s",
            (channel_id,),
        ).fetchone()
        if row is None or row[2] is None:
            return None if row is None else row[0]
        return self._open_name(channel_id, row[1], str(row[2]), row[3])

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
    ) -> Cursor:
        """Widen what was seen. It never narrows, and a finished backfill stays finished, so
        repeating or reordering calls does no harm. Call it after the messages are stored.

        ``refused``, ``understood`` and ``read_at`` as in :meth:`note_refused`. In the same
        transaction: a stop can't leave a message behind the cursor that nobody knows of."""
        with self._write():
            many = self._note_refused(channel_id, refused, understood, read_at)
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
        return self.cursor(channel_id)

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
            self._execute(
                "DELETE FROM kept_out_edits WHERE message_id = ANY(%s) AND noted_at < %s",
                (list(message_ids), self._certain(read_at)),
            )

    def _ask_if_refused(self, channel_id: int, message_id: int) -> None:
        """At the end of a write that stored a version of the message. If it is still refused, or a
        wish kept an edit of it out, that version may be the older one: the message stays hidden,
        and Discord is asked for it."""
        kept_out = self._execute("DELETE FROM kept_out_edits WHERE message_id = %s", (message_id,))
        if kept_out.rowcount > 0:
            self._refuse(channel_id, message_id, Cause.WISH, None)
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

    def _note_wish(self, msg: Message) -> None:
        """Inside a write that keeps this edit out for its member's wish. If the message isn't
        stored, an older version may still be on its way, and be written once the member is back in.
        Then it has to be hidden. Only if the message itself was written outside every opt-out, or
        it would never be stored; and nothing is noted for an erased member."""
        if msg.edited_at is None or self._is_stored(msg.id) or self._removed(msg.id):
            return
        digest = self.keyring.author_hash(msg.author.id)
        never = self._execute(
            "SELECT 1 WHERE EXISTS (SELECT 1 FROM rights.erasures WHERE author_hash = %s)"
            " OR EXISTS (SELECT 1 FROM rights.opt_outs WHERE author_hash = %s"
            " AND opted_out_at <= %s)"
            " OR NOT EXISTS (SELECT 1 FROM channels WHERE channel_id = %s)",
            (digest, digest, msg.created_at, msg.channel_id),
        ).fetchone()
        if never is not None or self._written_while_out(msg.author.id, msg.created_at):
            return
        if self._takes(msg.channel_id, msg.id, msg.created_at):
            self._execute(
                "INSERT INTO kept_out_edits (message_id) VALUES (%s)"
                " ON CONFLICT (message_id) DO UPDATE SET noted_at = now()",
                (msg.id,),
            )

    def refused_messages(self) -> dict[int, tuple[int, ...]]:
        """Channel → IDs of messages that were read and passed, but never stored. Not those that a
        member's wish keeps out (``kept_out_edits``): they aren't missing."""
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

    def forget_cached_keys(self) -> None:
        """Drop unwrapped keys from memory (after an erasure elsewhere, or on shutdown)."""
        self._keys.clear()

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
        # (Words that were redacted are gone already, and are no history either.)
        if self._lift_mark(message_id) or not self.policy.keep_edit_history:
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

    # ---------- words a member replaced ----------
    #
    # A member edited a stored message, and the new words may not be kept because they had opted
    # out. The old ones may be exactly what they wanted gone, so they are **removed for good** (the
    # owner's decision), files and link previews included. The message's row stays, and its number
    # in `rights.withheld` says why it has no words: "[text removed: edited by the member]". Only
    # an edit from after the latest opt-in brings new ones. An edit that left nothing counts, too.
    #
    # This can't be undone, so two things must be true of a version that was understood: Discord's
    # edit time is later than that of the stored one, and the words or the files really differ.
    # Discord also tells of link previews, pins and flags, and perhaps with a new edit time; a
    # moderator can switch off the previews of somebody else's message. So previews don't count. The
    # new words are compared in memory, and nothing is stored about that. If nobody can tell,
    # because the bot couldn't see the content, the message is only hidden until Discord was asked.
    #
    # The mark outlives its message, so an old archive backup doesn't bring the words back: until
    # `Checks.restored` has removed them again, `is_withheld` (migration 0006) hides them. Whatever
    # shows content asks `is_hidden`, which adds the messages with a newer version nobody
    # understands (0009), and after a restore every channel that wasn't checked yet (0010). It asks
    # **in the same query** as the content: between two queries the mark could go, and the old words
    # would slip through. For the same reason the function must stay STABLE (0007 says why).

    def _redact_if_replaced(
        self, msg: Message, content_known: bool, read_at: datetime | None, gone: list[str]
    ) -> None:
        """Inside a write that can't keep this version because its member is or was out: if the
        message is stored, theirs, older than this version, and says something else, remove its
        words and note the ID. Neither that it was compared nor when it was edited is noted. Never
        for a bot: that one isn't captured is the operator's choice.

        A thread started from the message loses its name (``is_nameless``, migration 0012)."""
        if msg.edited_at is None or msg.author.is_bot or msg.author.webhook:
            return
        older = self._execute(
            "SELECT 1 FROM messages WHERE message_id = %s AND author_id = %s"
            " AND (edited_at IS NULL OR edited_at < %s) FOR UPDATE",
            (msg.id, msg.author.id, msg.edited_at),
        ).fetchone()
        if older is None:
            return
        differs = self._differs(msg, content_known)
        if differs is None:
            self._refuse(msg.channel_id, msg.id, Cause.NOT_UNDERSTOOD, read_at)
        if not differs:
            return
        gone += [str(r[0]) for r in self._execute("SELECT * FROM redact_words(%s)", (msg.id,))]
        new = self._execute(
            "INSERT INTO rights.withheld (message_id) VALUES (%s) ON CONFLICT DO NOTHING",
            (msg.id,),
        )
        if new.rowcount > 0:
            self._hide_thread_name(msg.id)

    def _differs(self, msg: Message, content_known: bool) -> bool | None:
        """Whether the text or the files of this version are others than the stored ones, link
        previews aside. None if nobody can tell. False if the stored words are gone already."""
        row = self._execute(
            "SELECT r.revision, r.sealed, k.key_id::text, k.wrapped_key FROM message_revisions r"
            " JOIN keystore.author_keys k USING (key_id) WHERE r.message_id = %s"
            " ORDER BY r.revision DESC LIMIT 1",
            (msg.id,),
        ).fetchone()
        if row is None:
            return False
        if msg.is_blank and not content_known:
            return None
        try:
            key = self._open(str(row[2]), row[3])
            old = json.loads(
                crypto.open_sealed(key, bytes(row[1]), f"message:{msg.id}:{row[0]}".encode())
            )
            old_files = {
                int(file): json.loads(
                    crypto.open_sealed(
                        self._open(str(key_id), wrapped),
                        bytes(meta),
                        f"attachment:{file}:meta".encode(),
                    )
                )
                for file, meta, key_id, wrapped in self._execute(
                    "SELECT a.attachment_id, a.sealed_meta, k.key_id::text, k.wrapped_key"
                    " FROM attachments a JOIN keystore.author_keys k USING (key_id)"
                    " WHERE a.message_id = %s",
                    (msg.id,),
                ).fetchall()
            }
        except crypto.CryptoError:
            return None
        new = pseudonymize(self.keyring, msg.payload())
        return (
            any(old.get(part) != new.get(part) for part in ("content", "left_out"))
            or {a.id: self._file_meta(a) for a in msg.attachments} != old_files
        )

    def _file_meta(self, att: Attachment) -> dict[str, str | None]:
        """What is sealed of a file's description: both can be the member's words."""
        return {
            "filename": pseudonymize_text(self.keyring, att.filename),
            "description": None
            if att.description is None
            else pseudonymize_text(self.keyring, att.description),
        }

    def _stays_withheld(self, message_id: int, author_id: int, edited_at: datetime | None) -> bool:
        """Inside a write: whether the message is marked and this version isn't from after the
        member's latest opt-in. Then it may be a version they replaced while they were out."""
        row = self._execute(
            "SELECT is_withheld(%s) AND NOT coalesce(%s::timestamptz > (SELECT max(opted_in_at)"
            " FROM rights.opt_out_periods WHERE author_hash = %s), false)",
            (message_id, edited_at, self.keyring.author_hash(author_id)),
        ).fetchone()
        return bool(row and row[0])

    def _lift_mark(self, message_id: int) -> bool:
        """Newer words are being stored, and :meth:`_stays_withheld` was asked. The thread may have
        a name again, but the one it has now can still say the old words. So this counts as one more
        hiding: a name asked for before it isn't taken, the first one after it is kept but not
        shown, and the next one that differs is shown."""
        lifted = self._execute("DELETE FROM rights.withheld WHERE message_id = %s", (message_id,))
        if lifted.rowcount > 0:
            self._hide_thread_name(message_id)
        return lifted.rowcount > 0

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

        Not stored: bots and webhooks (by default), excluded members, removed messages (including
        a deletion seen early), messages of a deleted channel or past its retention, new ones in a
        channel off the list, and versions no newer than the one in the store. A newer version
        replaces the text, so an edit is stored with this, too.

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
        gone: list[str] = []
        with self._write_files() as written:
            stored = self._save_message(
                msg, source, attachment_data, content_known, read_at, written, gone
            )
        if gone:
            self.sweep(gone)
        return stored

    def _save_message(
        self,
        msg: Message,
        source: str,
        attachment_data: dict[int, bytes] | None,
        content_known: bool,
        read_at: datetime | None,
        written: list[str],
        gone: list[str],
    ) -> bool:
        """Inside the write. ``written`` takes the files put on the volume, ``gone`` the ones to
        delete there after the commit."""
        admitted = self._admit(msg.author)
        self._lock_message(msg.id)
        if not admitted or self._written_while_out(msg.author.id, msg.created_at, msg.edited_at):
            self._redact_if_replaced(msg, content_known, read_at, gone)
            self._note_wish(msg)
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
        if self._stays_withheld(msg.id, msg.author.id, msg.edited_at):
            return False
        payload = pseudonymize(self.keyring, msg.payload())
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
                msg.reply_to_id,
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
        self._lift_mark(msg.id)
        self._seal_revision(msg.id, 0, None, key, payload)
        for att in msg.attachments:
            data = (attachment_data or {}).get(att.id)
            self._insert_attachment(msg.id, att, key, data, written)
        self._understood([msg.id], read_at)
        self._ask_if_refused(msg.channel_id, msg.id)
        return True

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
        """How many files aren't stored, by state. Those of withheld messages aren't asked for."""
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

        Refused for excluded members, removed or withheld messages, a file that is removed or stored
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
            _json(self._file_meta(att)),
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
        store it afterwards. Either way the thread started from it loses its name. Returns whether a
        stored message was removed.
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
                # Removed by retention before: now it is a wish, too, and its thread's name goes.
                self._execute(
                    "UPDATE redactions SET reason = %s"
                    " WHERE message_id = %s AND reason = 'retention'",
                    (reason, message_id),
                )
            self._hide_thread_name(message_id)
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
            self._hide_thread_name(message_id)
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
        if paths is None:  # the periodic run: an idle writer notices erasures made elsewhere
            seen = self._execute("SELECT count(*) FROM rights.erasures").fetchone()
            self._notice_erasures(int(seen[0]) if seen else 0)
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
        """Forget early markers whose message never came, and edits that a wish kept out; return how
        many. Only between two pages, and with no event older than ``kept`` waiting: either could
        still bring the message."""
        with self._write():
            gone = self._execute(
                "WITH d AS (DELETE FROM early_deletions WHERE message_id IN (SELECT message_id"
                " FROM early_deletions WHERE seen_at < now() - %s ORDER BY message_id FOR UPDATE)"
                " RETURNING 1),"
                " e AS (DELETE FROM kept_out_edits WHERE message_id IN (SELECT message_id"
                " FROM kept_out_edits WHERE noted_at < now() - %s ORDER BY message_id FOR UPDATE)"
                " RETURNING 1)"
                " SELECT (SELECT count(*) FROM d) + (SELECT count(*) FROM e)",
                (kept, kept),
            ).fetchone()
        return int(gone[0]) if gone else 0

    def expire_marks(self, backup_days: int) -> int:
        """Forget the marks of redacted messages that no archive backup can bring back any more;
        return how many. ``backup_days``: the age of the oldest backup that could still be restored.

        Never the mark of a stored message. For a removed one, a backup that holds it is older than
        its redaction record, or than the last restore: that may have brought the message back, and
        a second one the old record. So the later of the two counts, plus :data:`BACKUP_MARGIN`.
        With neither, the mark stays.

        What is remembered about hidden thread names (migration 0011) ends likewise, counted from
        the day the name was hidden: every later backup knows that itself. It isn't in the
        result."""
        if backup_days < 1:
            raise ValueError("backups are kept for at least 1 day")
        kept = timedelta(days=backup_days) + BACKUP_MARGIN
        with self._write():
            self._execute(
                "DELETE FROM rights.hidden_names WHERE"
                " greatest(hidden_on::timestamp AT TIME ZONE 'UTC',"
                " (SELECT max(restored_at) FROM restores)) < now() - %s",
                (kept,),
            )
            return self._execute(
                "DELETE FROM rights.withheld w"
                " WHERE NOT EXISTS (SELECT 1 FROM messages m WHERE m.message_id = w.message_id)"
                " AND greatest("  # it ignores a missing one
                "(SELECT r.redacted_at FROM redactions r WHERE r.message_id = w.message_id),"
                " (SELECT max(restored_at) FROM restores)) < now() - %s",
                (kept,),
            ).rowcount

    # ---------- reading back (renderer, tests) ----------

    def read_message(self, message_id: int) -> dict[str, Any] | None:
        """The latest revision's content, opened with the author's key; None if the message is gone.

        Of a message whose member edited it while out it returns only ``{"withheld": True}``. Its
        words are gone for good, and a book shows "[text removed: edited by the member]".
        ``until_understood`` is added if only a newer version nobody understands hides it, and
        ``until_checked`` if only a restore does (:meth:`icearchive.store.checks.Checks.restored`).
        """
        row = self._execute(
            "SELECT r.revision, r.sealed, k.key_id::text, k.wrapped_key,"
            " is_withheld(m.message_id), is_outdated(m.message_id), is_hidden(m.message_id)"
            " FROM messages m LEFT JOIN message_revisions r USING (message_id)"
            " LEFT JOIN keystore.author_keys k USING (key_id)"
            " WHERE m.message_id = %s ORDER BY r.revision DESC LIMIT 1",
            (message_id,),
        ).fetchone()
        if row is None:
            return None
        if row[4] or row[1] is None:
            return {"withheld": True}
        if row[5]:
            return {"withheld": True, "until_understood": True}
        if row[6]:
            return {"withheld": True, "until_checked": True}
        opened = crypto.open_sealed(
            self._open(str(row[2]), row[3]),
            bytes(row[1]),
            f"message:{message_id}:{row[0]}".encode(),
        )
        return dict(json.loads(opened), revision=row[0])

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
