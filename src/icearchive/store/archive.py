"""Writing captured messages into the raw store, members' rights first.

Every write goes through :class:`Archive`:

* **Exclusions first.** A member on the erasure list or the opt-out list (both by keyed hash) is
  never stored: their messages, edits, profiles and attachments are dropped before any key is made.
* **A removed message stays removed.** A message with a redaction record is never stored again, even
  if a later backfill sees it.
* **Everything a member wrote is sealed** with that member's data key before it reaches the database
  or the blob volume. The data key is kept only wrapped by the key-encryption key (KEK).

The caller owns the connection. :class:`Archive` switches it to autocommit, so each public method is
exactly one transaction (its ``transaction()`` block) and its locks end when that block does.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from icearchive import crypto
from icearchive.model import Attachment, Author, Message
from icearchive.store.blobs import BlobStore

if TYPE_CHECKING:
    import psycopg

    from icearchive.config import CryptoSettings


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


def _json(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str).encode("utf-8")


class Archive:
    def __init__(
        self, conn: psycopg.Connection[tuple[Any, ...]], keyring: Keyring, blobs: BlobStore
    ):
        from psycopg.pq import TransactionStatus

        if conn.info.transaction_status != TransactionStatus.IDLE:
            raise RuntimeError("give Archive a connection with no transaction open")
        conn.autocommit = True
        self.conn = conn
        self.keyring = keyring
        self.blobs = blobs
        self._keys: dict[int, tuple[str, bytes]] = {}  # author_id → (key_id, data key)

    # ---------- members' choices ----------

    def _lock_member(self, author_id: int, exclusive: bool) -> None:
        """Serialize writes with a member's opt-out or erasure. Call inside a transaction.

        Writes take the member's lock shared, so they run side by side; an opt-out or erasure takes
        it exclusively. An opt-out therefore waits for writes already in flight, and every write
        that starts after it sees it. Released at commit or rollback.
        """
        key = int.from_bytes(self.keyring.author_hash(author_id)[:8], "big", signed=True)
        fn = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
        self.conn.execute(f"SELECT {fn}(%s)", (key,))

    def _admit(self, author_id: int) -> bool:
        """Inside a write's transaction: lock the member, then check they may be stored."""
        self._lock_member(author_id, exclusive=False)
        return not self.is_excluded(author_id)

    def is_excluded(self, author_id: int) -> bool:
        """True if the member was erased or opted out."""
        h = self.keyring.author_hash(author_id)
        row = self.conn.execute(
            "SELECT EXISTS (SELECT 1 FROM erasures WHERE author_hash = %s)"
            " OR EXISTS (SELECT 1 FROM opt_outs WHERE author_hash = %s)",
            (h, h),
        ).fetchone()
        return bool(row and row[0])

    def opt_out(self, author_id: int) -> None:
        """Stop archiving a member from now on. What was captured stays until they delete it."""
        with self.conn.transaction():
            self._lock_member(author_id, exclusive=True)
            self.conn.execute(
                "INSERT INTO opt_outs (author_hash) VALUES (%s) ON CONFLICT DO NOTHING",
                (self.keyring.author_hash(author_id),),
            )
        self._keys.pop(author_id, None)

    def opt_in(self, author_id: int) -> None:
        """Archive a member again (an opt-out can be undone; an erasure can't)."""
        with self.conn.transaction():
            self.conn.execute(
                "DELETE FROM opt_outs WHERE author_hash = %s",
                (self.keyring.author_hash(author_id),),
            )

    # ---------- the server ----------

    def ensure_guild(self, guild_id: int, name: str) -> None:
        with self.conn.transaction():
            self.conn.execute(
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
        archived: bool = True,
    ) -> None:
        with self.conn.transaction():
            self.conn.execute(
                "INSERT INTO channels (channel_id, guild_id, parent_id, kind, name, archived)"
                " VALUES (%s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (channel_id) DO UPDATE SET name = EXCLUDED.name,"
                " parent_id = EXCLUDED.parent_id, archived = EXCLUDED.archived",
                (channel_id, guild_id, parent_id, kind, name, archived),
            )

    # ---------- keys ----------

    def _author_key(self, author: Author) -> tuple[str, bytes]:
        """The member's live data key, made on first sight. Call inside a transaction."""
        cached = self._keys.get(author.id)
        if cached:
            return cached
        self.conn.execute(
            "INSERT INTO authors (author_id, is_bot) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (author.id, author.is_bot),
        )
        row = self.conn.execute(
            "SELECT key_id::text, wrapped_key FROM keystore.author_keys"
            " WHERE author_id = %s AND destroyed_at IS NULL FOR UPDATE",
            (author.id,),
        ).fetchone()
        if row:
            key_id, data_key = row[0], crypto.unwrap_key(self.keyring.kek, row[1], row[0])
        else:
            key_id, data_key = str(uuid.uuid4()), crypto.new_key()
            self.conn.execute(
                "INSERT INTO keystore.author_keys (key_id, author_id, kek_id, wrapped_key)"
                " VALUES (%s, %s, %s, %s)",
                (
                    key_id,
                    author.id,
                    self.keyring.kek_id,
                    crypto.wrap_key(self.keyring.kek, data_key, key_id),
                ),
            )
        self._keys[author.id] = (key_id, data_key)
        return key_id, data_key

    def erase(self, author_id: int) -> list[str]:
        """Erase a member (``erase_author``), serialized with in-flight writes like an opt-out.

        Phase 3's erasure command calls this; it returns nothing about the member. Their files are
        removed after the commit.
        """
        with self.conn.transaction():
            self._lock_member(author_id, exclusive=True)
            paths = [
                r[0]
                for r in self.conn.execute(
                    "SELECT * FROM erase_author(%s, %s)",
                    (author_id, self.keyring.author_hash(author_id)),
                )
            ]
        self._keys.pop(author_id, None)
        for path in paths:
            self.blobs.delete(path)
        return paths

    def forget_cached_keys(self) -> None:
        """Drop unwrapped keys from memory (after an erasure, or on shutdown)."""
        self._keys.clear()

    # ---------- messages ----------

    def _is_redacted(self, message_id: int) -> bool:
        row = self.conn.execute(
            "SELECT EXISTS (SELECT 1 FROM redactions WHERE message_id = %s)", (message_id,)
        ).fetchone()
        return bool(row and row[0])

    def save_message(
        self,
        msg: Message,
        source: str,
        attachment_data: dict[int, bytes] | None = None,
    ) -> bool:
        """Store a new message (revision 0) with its attachments; return whether it was stored.

        Not stored: excluded members, removed messages, and messages already in the store (a later
        version of one arrives through :meth:`save_edit`).
        """
        if source not in ("backfill", "live"):
            raise ValueError("source is 'backfill' or 'live'")
        if self.is_excluded(msg.author.id):  # cheap early exit; the check that counts is below
            return False
        written: list[str] = []
        try:
            with self.conn.transaction():
                if not self._admit(msg.author.id) or self._is_redacted(msg.id):
                    return False
                key_id, data_key = self._author_key(msg.author)
                row = self.conn.execute(
                    "INSERT INTO messages (message_id, channel_id, author_id, created_at, kind,"
                    " reply_to_id, pinned, capture_source) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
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
                    ),
                ).fetchone()
                if row is None:
                    return False
                self._insert_revision(msg.id, 0, None, key_id, data_key, msg.payload())
                for att in msg.attachments:
                    data = (attachment_data or {}).get(att.id)
                    path = self._insert_attachment(msg.id, att, key_id, data_key, data)
                    if path:
                        written.append(path)
        except Exception:
            for path in written:  # the transaction rolled back; don't leave orphaned files
                self.blobs.delete(path)
            raise
        return True

    def _insert_revision(
        self,
        message_id: int,
        revision: int,
        edited_at: datetime | None,
        key_id: str,
        data_key: bytes,
        payload: dict[str, Any],
    ) -> None:
        sealed = crypto.seal(data_key, _json(payload), f"message:{message_id}:{revision}".encode())
        self.conn.execute(
            "INSERT INTO message_revisions (message_id, revision, edited_at, key_id, sealed)"
            " VALUES (%s, %s, %s, %s, %s)",
            (message_id, revision, edited_at, key_id, sealed),
        )

    def _insert_attachment(
        self,
        message_id: int,
        att: Attachment,
        key_id: str,
        data_key: bytes,
        data: bytes | None,
    ) -> str | None:
        meta = crypto.seal(
            data_key,
            _json({"filename": att.filename, "description": att.description}),
            f"attachment:{att.id}:meta".encode(),
        )
        path = digest = None
        if data is not None:
            path, digest = self.blobs.put(
                crypto.seal(data_key, data, f"attachment:{att.id}:blob".encode())
            )
        self.conn.execute(
            "INSERT INTO attachments (attachment_id, message_id, key_id, sealed_meta, content_type,"
            " size_bytes, width, height, blob_path, blob_sha256, fetched_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (attachment_id) DO NOTHING",
            (
                att.id,
                message_id,
                key_id,
                meta,
                att.content_type,
                att.size,
                att.width,
                att.height,
                path,
                digest,
                datetime.now(UTC) if path else None,
            ),
        )
        return path

    def save_edit(
        self, message_id: int, author: Author, edited_at: datetime, payload: dict[str, Any]
    ) -> bool:
        """Add an edit as a new revision; return whether one was added.

        Skipped when the member is excluded, the message isn't in the store (removed, or never
        captured), or this edit (same ``edited_at``) is already recorded.
        """
        if self.is_excluded(author.id):
            return False
        with self.conn.transaction():
            if not self._admit(author.id):
                return False
            row = self.conn.execute(
                "SELECT author_id FROM messages WHERE message_id = %s FOR UPDATE", (message_id,)
            ).fetchone()
            if row is None or int(row[0]) != author.id:
                return False
            seen = self.conn.execute(
                "SELECT max(revision), bool_or(edited_at = %s) FROM message_revisions"
                " WHERE message_id = %s",
                (edited_at, message_id),
            ).fetchone()
            if seen is None or seen[0] is None or seen[1]:
                return False
            key_id, data_key = self._author_key(author)
            self._insert_revision(
                message_id, int(seen[0]) + 1, edited_at, key_id, data_key, payload
            )
        return True

    def delete_message(self, message_id: int, reason: str = "deleted_on_discord") -> bool:
        """Replace a message with a content-free redaction record and remove its files."""
        with self.conn.transaction():
            existed = self.conn.execute(
                "SELECT EXISTS (SELECT 1 FROM messages WHERE message_id = %s)", (message_id,)
            ).fetchone()
            paths = [
                r[0]
                for r in self.conn.execute(
                    "SELECT * FROM redact_message(%s, %s)", (message_id, reason)
                )
            ]
        for path in paths:
            self.blobs.delete(path)
        return bool(existed and existed[0])

    def delete_messages(self, message_ids: list[int], reason: str = "deleted_on_discord") -> int:
        """Bulk delete; return how many stored messages were replaced by redaction records."""
        return sum(self.delete_message(mid, reason) for mid in message_ids)

    def save_profile(self, author: Author, captured_at: datetime | None = None) -> bool:
        """Store a sealed snapshot of a member's names and avatar hash."""
        if self.is_excluded(author.id):
            return False
        when = captured_at or datetime.now(UTC)
        with self.conn.transaction():
            if not self._admit(author.id):
                return False
            key_id, data_key = self._author_key(author)
            sealed = crypto.seal(
                data_key,
                _json(author.profile()),
                f"profile:{author.id}:{when.isoformat()}".encode(),
            )
            self.conn.execute(
                "INSERT INTO author_profiles (author_id, captured_at, key_id, sealed)"
                " VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (author.id, when, key_id, sealed),
            )
        return True

    # ---------- reading back (renderer, tests) ----------

    def read_message(self, message_id: int) -> dict[str, Any] | None:
        """The latest revision's content, opened with the author's key; None if gone."""
        row = self.conn.execute(
            "SELECT r.revision, r.sealed, k.key_id::text, k.wrapped_key"
            " FROM message_revisions r JOIN keystore.author_keys k USING (key_id)"
            " WHERE r.message_id = %s ORDER BY r.revision DESC LIMIT 1",
            (message_id,),
        ).fetchone()
        if row is None:
            return None
        data_key = crypto.unwrap_key(self.keyring.kek, row[3], row[2])
        opened = crypto.open_sealed(data_key, row[1], f"message:{message_id}:{row[0]}".encode())
        return dict(json.loads(opened), revision=row[0])

    def read_attachment(self, attachment_id: int) -> bytes | None:
        row = self.conn.execute(
            "SELECT a.blob_path, k.key_id::text, k.wrapped_key FROM attachments a"
            " JOIN keystore.author_keys k USING (key_id) WHERE a.attachment_id = %s",
            (attachment_id,),
        ).fetchone()
        if row is None or row[0] is None:
            return None
        data_key = crypto.unwrap_key(self.keyring.kek, row[2], row[1])
        return crypto.open_sealed(
            data_key, self.blobs.get(row[0]), f"attachment:{attachment_id}:blob".encode()
        )
