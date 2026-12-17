# Raw store

The raw store is IceArchive's master copy: every book is rebuilt from it. It is PostgreSQL 17, shaped
from the start for members' rights (27 Nov), so Phase 3 adds commands, not a redesign. The schema lives in
`src/icearchive/store/migrations/` and is applied by `icearchive db migrate`.

## Tables

| Table | Holds | Member content? |
| --- | --- | --- |
| `guilds`, `channels` | The server and its channels; `channels.archived` is the admin's list; `retention_days` per channel | No (server names) |
| `authors` | A member by Discord user ID, and whether it's a bot | ID only |
| `author_keys` | Each author's data key, wrapped by the key-encryption key; a destroyed key keeps only its ID and time | No |
| `author_profiles` | Profile snapshots (user name, display name, avatar), sealed | Sealed |
| `messages` | Message metadata: channel, author, time, reply target, how it was captured | No text |
| `message_revisions` | Every version of the content; revision 0 is the original, each edit adds one | Sealed |
| `attachments` | Attachment metadata (sealed name and description), size, type, and the sealed file's path and hash | Sealed |
| `redactions` | What stands where a message was removed: message ID, channel, original time, reason, when | **Never** |
| `erasures` | Keyed hashes of erased members, so the bot doesn't capture them again | No ID |
| `rights_requests` | Deletion, erasure and download requests: kind, status, counts, keyed hash of the requester | No ID |
| `retention_runs` | Each retention run: channel, cutoff, how many messages it redacted | No |
| `capture_cursors` | Backfill progress per channel | No |
| `icearchive_migrations` | Applied migrations with checksums | No |

## How it keeps members' rights

**Encryption at rest, per author.** The application seals message content, attachment names and files,
and profiles with AES-256-GCM under the author's own data key (`icearchive.crypto`). The data key is
stored only wrapped by a key-encryption key (KEK) that lives in a secret file, never in the database. A
database dump, or a backup taken by the outside backup service, holds ciphertext only. Each sealed value
is bound to its place (for example `message:<id>:<revision>`), so it can't be moved to another row.

**Deletion leaves a content-free record.** `redact_message(id, reason)` removes the message, its
revisions and its attachment rows in one step, records only the message ID, channel, original time and
reason in `redactions`, and returns the sealed files to delete from the blob volume. Books show a
placeholder there, never content. Reasons: `deleted_on_discord`, `member_request`, `member_erasure`,
`moderator`, `retention`. A unit test checks the `redactions` table never gains an author or content
column.

**Erasure destroys the key.** `erase_author(id, hash)` redacts every message by the author, deletes their
profiles, destroys their data key (the wrapped key is set to null; a check constraint makes a destroyed
key hold no material), records a keyed hash of the ID in `erasures`, and deletes the author row. Old
backups still hold that author's ciphertext, but no copy of the data key exists any more, so they can't be
read (crypto-shredding). The keyed hash (HMAC with a secret pepper) lets the bot refuse to capture the
member again without keeping their Discord ID. [assumption: Phase 3 confirms this with the owner]

**Retention.** `apply_retention(now)` redacts messages older than each channel's `retention_days` and logs
the run. Channels without a value keep their messages until a member or the owner removes them.
[assumption: the default retention is the owner's call in Phase 3]

**Shutdown.** Destroying every data key and the KEK, then dropping the database and the blob volume, ends
the archive; Phase 3 writes the procedure.

## Things Phase 3 still decides

- Whether erasure also removes the member's messages from published books at once (a new edition) or at
  the next yearly run.
- The deletion command's scope (one message, a range, everything) and confirmation.
- KEK rotation: re-wrapping every live data key under a new `kek_id`.

## IDs

Discord IDs are unsigned 64-bit snowflakes. They fit a signed `bigint` until about 2084, so the schema
uses `bigint` with a positive check.
