# Raw store

The raw store is IceArchive's master copy: every book is rebuilt from it. It is PostgreSQL 17, shaped
from the start for members' rights (27 Nov), so Phase 3 adds commands, not a redesign. The schema lives in
`src/icearchive/store/migrations/` and is applied by `icearchive db migrate`.

## Tables

| Table | Holds | Member content? |
| --- | --- | --- |
| `guilds`, `channels` | The server and its channels; `channels.archived` is the admin's list; `retention_days` per channel | No (server names) |
| `authors` | A member by Discord user ID, and whether it's a bot | ID only |
| `keystore.author_keys` | Each author's data key, wrapped by the key-encryption key; a destroyed key keeps only its ID and time. In its own schema, backed up separately | No |
| `author_profiles` | Profile snapshots (user name, display name, avatar), sealed | Sealed |
| `messages` | Message metadata: channel, author, time, reply target, how it was captured | No text |
| `message_revisions` | Every version of the content; revision 0 is the original, each edit adds one | Sealed |
| `attachments` | Attachment metadata (sealed name and description), size, type, and the sealed file's path and hash | Sealed |
| `redactions` | What stands where a message was removed: message ID, channel, original time, reason, when | **Never** |
| `erasures` | Keyed hashes of erased members, so the bot doesn't capture them again | No ID |
| `opt_outs` | Keyed hashes of members who asked not to be archived from now on (migration 0002) | No ID |
| `rights_requests` | Deletion, erasure and download requests: kind, status, counts, keyed hash of the requester | No ID |
| `retention_runs` | Each retention run: channel, cutoff, how many messages it redacted | No |
| `capture_cursors` | Backfill progress per channel | No |
| `icearchive_migrations` | Applied migrations with checksums | No |

## How it keeps members' rights

**Encryption at rest, per author.** The application seals message content, attachment names and files,
and profiles with AES-256-GCM under the author's own data key (`icearchive.crypto`). The data key is
stored only wrapped by a key-encryption key (KEK) that lives in a secret file, never in the database. The
wrapped keys sit in their own schema, `keystore`, which the archive's backups leave out (see *Backups*).
An archive backup holds ciphertext only, and holds no key that could open it. Each sealed value
is bound to its place (for example `message:<id>:<revision>`), so it can't be moved to another row.

**Deletion leaves a content-free record.** `redact_message(id, reason)` removes the message, its
revisions and its attachment rows in one step, records only the message ID, channel, original time and
reason in `redactions`, and returns the sealed files to delete from the blob volume. Books show a
placeholder there, never content. Reasons: `deleted_on_discord`, `member_request`, `member_erasure`,
`moderator`, `retention`. A unit test checks the `redactions` table never gains an author or content
column.

**Erasure destroys the key.** `erase_author(id, hash)` redacts every message by the author, deletes their
profiles, destroys their data key (the wrapped key is set to null; a check constraint makes a destroyed
key hold no material), records a keyed hash of the ID in `erasures`, and deletes the author row. In the
live database all of that happens at once. What older backups still hold, and for how long, is set out
under *Backups*. The keyed hash (HMAC with a secret pepper) lets the bot refuse to capture the
member again without keeping their Discord ID. [assumption: Phase 3 confirms this with the owner]

**Retention.** `apply_retention(now)` redacts messages older than each channel's `retention_days` and logs
the run. Channels without a value keep their messages until a member or the owner removes them.
[assumption: the default retention is the owner's call in Phase 3]

**Shutdown.** Destroying every data key and the KEK, then dropping the database and the blob volume, ends
the archive; Phase 3 writes the procedure.

## How capture writes (`icearchive.store.archive`)

- **Exclusions first.** Before anything is stored, a member's keyed hash is checked against `erasures`
  and `opt_outs`. An excluded member gets no author row, no key, no message, no profile and no file.
  Opting out is forward-looking and can be undone; erasure can't.
- **The check that counts is at write time.** Every write locks the member (a PostgreSQL advisory
  lock on their keyed hash, shared) inside its transaction and checks both lists under that lock. An
  opt-out or erasure takes the same lock exclusively. So an opt-out waits for writes already in
  flight, and a write that starts after it, such as the rest of a backfill page, stores nothing of
  theirs. Other members' writes aren't held up.
- **A removed message stays removed.** A message with a redaction record is never stored again, so a
  later backfill can't bring back something a member deleted.
- **Keys on first sight.** A member's data key is made with their first stored message and reused
  after that; it's cached unwrapped in memory only while the process runs.
- **Edits** become new revisions, once each (an edit seen twice is ignored); an edit claiming another
  author is refused.
- **Attachments** are sealed with the author's key and written to the blob volume under the SHA-256 of
  the ciphertext (temporary file, then rename). A failed database write removes the files it just made;
  a deletion removes its files after the database commits.

## What an opt-out does

**Settled (built):**

- From the moment the opt-out commits: none of the member's new messages, edits, profile snapshots or
  files are stored. An edit to one of their earlier messages isn't stored either, so the archive keeps
  the version from before the opt-out.
- Deletions still apply: a message the member deletes on Discord becomes a redaction record, opted out
  or not.
- The lists hold only a keyed hash, never the Discord ID. Opting back in removes the entry; an erasure
  can't be undone.

**Open, parked for the owner** (members' rights; the recommendations are mine):

1. **Messages stored before the opt-out.** Recommendation: they stay unless the member also asks for
   them to go, and the opt-out command offers that in the same step ("stop archiving me" or "stop and
   erase what's stored").
2. **Replies and quotes by others that contain the member's words.** Recommendation: other members'
   messages stay as their authors wrote them. A reply to a message that isn't in the archive shows as
   a reply to "a message not in the archive". A member can ask for a specific quote to be removed,
   handled as a moderator redaction.
3. **Mentions of the member in others' messages.** Recommendation: books never print Discord IDs. A
   mention of an opted-out or erased member shows as "@a member", without a name.

## Backups

Two backup streams, with different retention. This is what makes erasure reach the backups
(decided 17 Dec, `by claude`, veto open).

| Stream | Holds | How | Retention [assumption] |
| --- | --- | --- | --- |
| Archive | Every schema except `keystore`: ciphertext, metadata, redaction records; plus the blob volume | Logical dump, `pg_dump --exclude-schema=keystore` | Bounded: **35 days** |
| Keystore | Only `keystore` (wrapped data keys) | Logical dump, `pg_dump --schema=keystore` | Short: **7 days** |

Rules:

- Backups are logical dumps only. No physical base backups, WAL archiving or point-in-time recovery,
  because those copy the keystore along with everything else.
- The KEK is kept apart from both streams. A wrapped key is useless without it, but the erasure promise
  below doesn't rely on the KEK staying secret.
- Restoring needs both streams: the latest keystore dump with an archive dump no newer than it. A data key
  created after that keystore dump is lost, along with the content sealed under it. Take the keystore
  dump at least as often as the archive dump.

**What an erasure reaches, and when:**

| After | Gone |
| --- | --- |
| At once | In the live database: content (key destroyed), messages, profiles, the author row |
| 7 days | The last keystore backup holding the wrapped key ages out. No copy of the key exists, so the author's content can't be read from **any** archive backup, of any age |
| 35 days | The last archive backup holding the author's plaintext metadata (Discord user ID, message times and channels, no content) ages out |

The privacy policy states both delays.

## Things Phase 3 still decides

- Whether erasure also removes the member's messages from published books at once (a new edition) or at
  the next yearly run.
- The deletion command's scope (one message, a range, everything) and confirmation.
- KEK rotation: re-wrapping every live data key under a new `kek_id`. This is good hygiene, not part of
  the erasure promise (that rests on the keystore's short backup retention).
- Whether to replace `messages.author_id` with an internal reference whose mapping lives in the keystore.
  That would cut the 35-day metadata delay to 7 days. Default: keep the plaintext ID and the 35-day
  delay.

## IDs

Discord IDs are unsigned 64-bit snowflakes. They fit a signed `bigint` until about 2084, so the schema
uses `bigint` with a positive check.
