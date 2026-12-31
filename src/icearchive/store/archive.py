"""Writing captured messages into the raw store, members' rights first.

Every write goes through :class:`Archive`:

* **Exclusions first, checked under a lock.** Each write locks the member (shared) inside its
  transaction and checks the erasure and opt-out lists there; an opt-out or erasure takes the lock
  exclusively. A write that starts after an opt-out stores nothing of that member.
* **A removed message stays removed.** Each message is locked by ID while it is stored or deleted. A
  deletion that arrives before its message is stored leaves a content-free early marker, and a
  database trigger refuses to store a message with a redaction record or an early marker.
* **An edit that arrives early** is kept sealed and applied when its message is stored.
* **Everything a member wrote is sealed** with that member's data key before it reaches the database
  or the blob volume. The data key is kept only wrapped by the key-encryption key (KEK).
* **Files follow their rows.** Files whose rows are dropped are queued for deletion in the same
  transaction and swept after the commit; files left by a failed write or a crash are swept as
  orphans once they are older than a grace period.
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
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, LiteralString

import psycopg

from icearchive import crypto
from icearchive.model import Attachment, Author, Message
from icearchive.policy import CapturePolicy
from icearchive.store.blobs import BlobStore

if TYPE_CHECKING:
    from icearchive.config import CryptoSettings

DISCORD_EPOCH_MS = 1_420_070_400_000
_MEMBER_LOCK = 0x1CEA_0001
_MESSAGE_LOCK = 0x1CEA_0002
_PEPPER_CHECK = b"icearchive:pepper-check:v1"
_RESTORE_RIGHTS = "restore the newest rights backup (the `rights` schema) before capture"
_USER_MENTION = re.compile(r"<@!?(\d{15,21})>")


class StoreError(Exception):
    """A database error, reported by SQLSTATE only."""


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


def snowflake_time(snowflake: int) -> datetime:
    """When a Discord ID was made (the message's creation time)."""
    return datetime.fromtimestamp(((snowflake >> 22) + DISCORD_EPOCH_MS) / 1000, tz=UTC)


def _json(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str).encode("utf-8")


def pseudonymize(keyring: Keyring, payload: dict[str, Any]) -> dict[str, Any]:
    """Replace user mentions with keyed pseudonyms: in the text, in every string of the embeds, and
    in the mention list.

    Called once, on entry to :meth:`Archive.save_message` and :meth:`Archive.save_edit`, so nothing
    is ever sealed with a member's ID in it, an early edit included.
    """

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            return _USER_MENTION.sub(lambda m: f"<@~{keyring.mention(int(m.group(1)))}>", value)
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


class Archive:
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
        self.check_rights()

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
            raise StoreError(f"database error {exc.sqlstate}") from None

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
            raise StoreError(f"database error {exc.sqlstate}") from None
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
            raise StoreError(f"database error {exc.sqlstate}") from None

    @contextmanager
    def _write(self) -> Iterator[None]:
        """One transaction; keys made inside are cached only if it commits; errors lose detail."""
        self._txn_keys = {}
        try:
            with self.conn.transaction():
                yield
        except psycopg.Error as exc:
            self._txn_keys = {}
            raise StoreError(f"database error {exc.sqlstate}") from None
        except BaseException:
            self._txn_keys = {}
            raise
        self._keys.update(self._txn_keys)
        self._txn_keys = {}

    def _lock_member(self, author_id: int, exclusive: bool) -> None:
        key = _int32(int.from_bytes(self.keyring.author_hash(author_id)[:8], "big"))
        if exclusive:
            self._execute("SELECT pg_advisory_xact_lock(%s, %s)", (_MEMBER_LOCK, key))
        else:
            self._execute("SELECT pg_advisory_xact_lock_shared(%s, %s)", (_MEMBER_LOCK, key))

    def _lock_message(self, message_id: int) -> None:
        self._execute("SELECT pg_advisory_xact_lock(%s, %s)", (_MESSAGE_LOCK, _int32(message_id)))

    def _admit(self, author: Author) -> bool:
        """Inside a write: lock the member, then check they may be stored."""
        if (author.is_bot or author.webhook) and not self.policy.capture_bots:
            return False
        self._lock_member(author.id, exclusive=False)
        return not self.is_excluded(author.id)

    # ---------- members' choices ----------

    def is_excluded(self, author_id: int) -> bool:
        """True if the member was erased or opted out."""
        h = self.keyring.author_hash(author_id)
        row = self._execute(
            "SELECT EXISTS (SELECT 1 FROM rights.erasures WHERE author_hash = %s)"
            " OR EXISTS (SELECT 1 FROM rights.opt_outs WHERE author_hash = %s)",
            (h, h),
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
        """Archive a member again (an opt-out can be undone; an erasure can't)."""
        with self._write():
            self._lock_member(author_id, exclusive=True)
            self._execute(
                "DELETE FROM rights.opt_outs WHERE author_hash = %s",
                (self.keyring.author_hash(author_id),),
            )

    def erase(self, author_id: int) -> int:
        """Erase a member (``erase_author``), serialized with their writes; return files removed."""
        with self._write():
            self._lock_member(author_id, exclusive=True)
            paths = [
                str(r[0])
                for r in self._execute(
                    "SELECT * FROM erase_author(%s, %s)",
                    (author_id, self.keyring.author_hash(author_id)),
                )
            ]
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

    def ensure_channel(
        self,
        channel_id: int,
        guild_id: int,
        name: str,
        kind: str = "text",
        parent_id: int | None = None,
        archived: bool | None = None,
    ) -> None:
        """Record a channel. ``archived`` changes only when given; a new channel starts unlisted."""
        with self._write():
            self._execute(
                "INSERT INTO channels (channel_id, guild_id, parent_id, kind, name, archived)"
                " VALUES (%s, %s, %s, %s, %s, coalesce(%s, false))"
                " ON CONFLICT (channel_id) DO UPDATE SET name = EXCLUDED.name,"
                " parent_id = EXCLUDED.parent_id,"
                " archived = coalesce(%s, channels.archived)",
                (channel_id, guild_id, parent_id, kind, name, archived, archived),
            )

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

    # ---------- messages ----------

    def _removed(self, message_id: int) -> bool:
        row = self._execute(
            "SELECT EXISTS (SELECT 1 FROM redactions WHERE message_id = %s)"
            " OR EXISTS (SELECT 1 FROM early_deletions WHERE message_id = %s)",
            (message_id, message_id),
        ).fetchone()
        return bool(row and row[0])

    def save_message(
        self, msg: Message, source: str, attachment_data: dict[int, bytes] | None = None
    ) -> bool:
        """Store a new message with its attachments; return whether it was stored.

        Not stored: bots and webhooks (by default), excluded members, removed messages (including
        a deletion seen early), and messages already in the store. An edit seen early is applied.
        """
        if source not in ("backfill", "live"):
            raise ValueError("source is 'backfill' or 'live'")
        if self.is_excluded(msg.author.id):  # cheap early exit; the check that counts is below
            return False
        payload = pseudonymize(self.keyring, msg.payload())  # once, before anything is sealed
        written: list[str] = []
        stored = False
        try:
            with self._write():
                if not self._admit(msg.author):
                    return False
                self._lock_message(msg.id)
                if self._removed(msg.id):
                    self._settle_early_deletion(msg)
                    return False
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
                    return False
                self._seal_revision(msg.id, 0, None, key, payload)
                for att in msg.attachments:
                    data = (attachment_data or {}).get(att.id)
                    self._insert_attachment(msg.id, att, key, data, written)
                self._apply_early_edit(msg, key)
                stored = True
        except BaseException:
            for path in written:  # rolled back: these files have no rows
                self.blobs.delete(path)
            raise
        return stored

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
            self._execute("DELETE FROM early_edits WHERE message_id = %s", (msg.id,))

    def _apply_early_edit(self, msg: Message, key: tuple[str, bytes]) -> None:
        row = self._execute(
            "DELETE FROM early_edits WHERE message_id = %s RETURNING author_id, edited_at, sealed",
            (msg.id,),
        ).fetchone()
        if row is None or int(row[0]) != msg.author.id:
            return
        if msg.edited_at is not None and row[1] <= msg.edited_at:
            return  # the stored version is already as new
        early = json.loads(
            crypto.open_sealed(key[1], bytes(row[2]), f"early-edit:{msg.id}".encode())
        )
        keep = set(early["attachments"]) if early.get("attachments") is not None else None
        self._record_edit(msg.id, row[1], key, early["payload"], keep)

    def _insert_attachment(
        self,
        message_id: int,
        att: Attachment,
        key: tuple[str, bytes],
        data: bytes | None,
        written: list[str],
    ) -> None:
        if data is not None and (
            len(data) > self.policy.max_attachment_bytes
            or (att.size is not None and len(data) != att.size)
        ):
            data = None  # too large, or not the size Discord reported (a cut-off download)
        meta = crypto.seal(
            key[1],
            _json({"filename": att.filename, "description": att.description}),
            f"attachment:{att.id}:meta".encode(),
        )
        path: str | None = None
        digest: bytes | None = None
        if data is not None:
            path, digest = self.blobs.put(
                crypto.seal(key[1], data, f"attachment:{att.id}:blob".encode())
            )
            written.append(path)
        row = self._execute(
            "INSERT INTO attachments (attachment_id, message_id, key_id, sealed_meta, content_type,"
            " size_bytes, width, height, blob_path, blob_sha256, fetched_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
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
            ),
        ).fetchone()
        if row is None and path is not None:  # already stored: the new file isn't needed
            self._execute(
                "INSERT INTO blob_garbage (blob_path) VALUES (%s) ON CONFLICT DO NOTHING", (path,)
            )

    def save_edit(
        self,
        message_id: int,
        author: Author,
        edited_at: datetime,
        payload: dict[str, Any],
        attachment_ids: set[int] | None = None,
    ) -> bool:
        """Apply an edit; return whether it was recorded (now, or early for later).

        ``attachment_ids`` are the attachments the message still has after the edit; any other is
        removed. Skipped for bots and webhooks (by default), excluded members, removed messages,
        another author's message, and an edit already seen.
        """
        if self.is_excluded(author.id):
            return False
        payload = pseudonymize(self.keyring, payload)  # once, before anything is sealed
        with self._write():
            if not self._admit(author):
                return False
            self._lock_message(message_id)
            if self._removed(message_id):
                return False
            row = self._execute(
                "SELECT author_id, edited_at FROM messages WHERE message_id = %s FOR UPDATE",
                (message_id,),
            ).fetchone()
            if row is not None and (
                int(row[0]) != author.id or (row[1] is not None and edited_at <= row[1])
            ):
                return False
            key = self._author_key(author)
            if row is None:  # not stored yet: keep it for when it is
                return self._save_early_edit(
                    message_id, author, edited_at, key, payload, attachment_ids
                )
            self._record_edit(message_id, edited_at, key, payload, attachment_ids)
        return True

    def _save_early_edit(
        self,
        message_id: int,
        author: Author,
        edited_at: datetime,
        key: tuple[str, bytes],
        payload: dict[str, Any],
        attachment_ids: set[int] | None,
    ) -> bool:
        kept = sorted(attachment_ids) if attachment_ids is not None else None
        sealed = crypto.seal(
            key[1],
            _json({"payload": payload, "attachments": kept}),
            f"early-edit:{message_id}".encode(),
        )
        row = self._execute(
            "INSERT INTO early_edits (message_id, author_id, edited_at, key_id, sealed)"
            " VALUES (%s, %s, %s, %s, %s)"
            " ON CONFLICT (message_id) DO UPDATE SET edited_at = EXCLUDED.edited_at,"
            " key_id = EXCLUDED.key_id, sealed = EXCLUDED.sealed"
            " WHERE early_edits.edited_at < EXCLUDED.edited_at"
            " AND early_edits.author_id = EXCLUDED.author_id"
            " RETURNING message_id",
            (message_id, author.id, edited_at, key[0], sealed),
        ).fetchone()
        return row is not None

    def delete_message(
        self, message_id: int, channel_id: int, reason: str = "deleted_on_discord"
    ) -> bool:
        """Replace a message with a content-free redaction record and remove its files.

        A message not stored yet gets an early marker instead, so a backfill page in flight can't
        store it afterwards. Returns whether a stored message was removed.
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
                self._execute("DELETE FROM early_edits WHERE message_id = %s", (message_id,))
        self.sweep(paths)
        return was_stored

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

    def sweep_orphans(self, grace: timedelta = timedelta(hours=1)) -> int:
        """Delete files no row references that are older than ``grace`` (left by a failed write
        or a crash before commit); return how many."""
        referenced = {
            str(r[0])
            for r in self._execute("SELECT blob_path FROM attachments WHERE blob_path IS NOT NULL")
        }
        return self.blobs.sweep_unreferenced(referenced, grace)

    # ---------- reading back (renderer, tests) ----------

    def read_message(self, message_id: int) -> dict[str, Any] | None:
        """The latest revision's content, opened with the author's key; None if gone."""
        row = self._execute(
            "SELECT r.revision, r.sealed, k.key_id::text, k.wrapped_key"
            " FROM message_revisions r JOIN keystore.author_keys k USING (key_id)"
            " WHERE r.message_id = %s ORDER BY r.revision DESC LIMIT 1",
            (message_id,),
        ).fetchone()
        if row is None:
            return None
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
            "SELECT a.blob_path, k.key_id::text, k.wrapped_key FROM attachments a"
            " JOIN keystore.author_keys k USING (key_id) WHERE a.attachment_id = %s",
            (attachment_id,),
        ).fetchone()
        if row is None or row[0] is None:
            return None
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
