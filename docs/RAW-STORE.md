# Raw store

The raw store is IceArchive's master copy: every book is rebuilt from it. It is PostgreSQL 17, shaped
from the start for members' rights (27 Nov), so Phase 3 adds commands, not a redesign. The schema lives in
`src/icearchive/store/migrations/` and is applied by `icearchive db migrate`.

## Tables

| Table | Holds | Member content? |
| --- | --- | --- |
| `guilds`, `channels` | The server and its channels; `channels.archived` is the admin's list; `retention_days` per channel; `deleted_at` once a channel is certainly deleted. A **thread's** name is its starter's words: sealed with their key, never in clear | Thread names, sealed |
| `authors` | A member by Discord user ID, and whether it's a bot | ID only |
| `keystore.author_keys` | Each author's data key, wrapped by the key-encryption key; a destroyed key keeps only its ID and time. In its own schema, backed up separately | No |
| `author_profiles` | Profile snapshots (user name, display name, avatar), sealed | Sealed |
| `messages` | Message metadata: channel, author, time, reply target, how it was captured | No text |
| `message_revisions` | The message's content: only the latest version (the owner's decision, 31 Dec); an edit replaces it under the next revision number | Sealed |
| `attachments` | Attachment metadata (sealed name and description), size, type, and the sealed file's path and hash | Sealed |
| `redactions` | What stands where a message was removed: message ID, channel, original time, reason, when | **Never** |
| `rights.erasures` | Keyed hashes of erased members, so the bot doesn't capture them again | No ID |
| `rights.opt_outs` | Keyed hashes of members who asked not to be archived from now on | No ID |
| `rights.key_checks` | Check values of the pepper and each KEK; capture refuses to start without them or on a mismatch | No |
| `early_deletions` | Deletions seen before their message was stored: message ID, channel, reason | No |
| `kept_out_edits` | Edits that an opt-out kept out before their message was stored: message ID and time, for 24 hours. In no backup | No |
| `rights.opt_out_periods` | Opt-outs that have ended, by keyed hash of the member | No ID |
| `rights.withheld` | IDs of messages whose words were removed because their member edited them while opted out | No |
| `rights.hidden_names` | IDs of threads whose name was hidden, how often, and the day, so that no older backup shows it again | No |
| `rights.deleted_messages` | IDs of messages deleted here on request while they are on Discord, the reason, and the day, so that nothing brings them back | No |
| `rights.capture_gaps` | When a channel was off the list, in Discord's time | No |
| `blob_garbage` | Sealed files whose rows are gone, queued for removal in the same transaction | No |
| `rights_requests` | Deletion, erasure and download requests: kind, status, counts, keyed hash of the requester | No ID |
| `retention_runs` | Each retention run: channel, cutoff, how many messages it redacted | No |
| `capture_cursors` | Per channel: oldest and newest message seen, and whether the backfill is finished | No |
| `capture_checks` | Per channel: since when a comparison with Discord is owed, how far it has come, and what the last one covered | No |
| `refused_messages` | IDs of messages that couldn't be stored, or have a newer version that couldn't: their channel, why, when, and whether Discord is still to be asked | No |
| `restores` | When the archive was restored from a backup: times only | No |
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

**Retention.** `Archive.apply_retention(now)` redacts, in batches, messages older than each channel's `retention_days` and logs
the run. Channels without a value keep their messages until a member or the owner removes them.
[assumption: the default retention is the owner's call in Phase 3]

**Shutdown.** Destroying every data key and the KEK, then dropping the database and the blob volume, ends
the archive; Phase 3 writes the procedure.

## How capture writes (`icearchive.store.archive`)

- **No start without the rights schema.** `icearchive rights init` records check values of the pepper
  and the KEK once. Capture refuses to start without them, or when the pepper or KEK doesn't match:
  a changed pepper would otherwise silently empty both exclusion lists.
- **Exclusions first, checked under a lock.** Every write locks the member (a PostgreSQL advisory lock
  on their keyed hash, shared) inside its transaction and checks `rights.erasures` and
  `rights.opt_outs` under that lock. An opt-out or erasure takes the same lock exclusively. An opt-out
  therefore waits for writes already in flight, and a write that starts after it, such as the rest of
  a backfill page, stores nothing of that member. Other members' writes aren't held up. An excluded
  member gets no author row, no key, no message, no profile and no file.
- **A removed message stays removed.** Each message is locked by ID while it's stored or deleted. A
  deletion that arrives before its message is stored (a backfill page in flight) leaves an early
  marker; when the page arrives, the marker becomes the redaction record and nothing is stored. A
  trigger makes the database itself refuse a message that has a redaction record or an early marker.
  A message deleted here on request, while it is still on Discord, is on a list in the rights schema
  (`rights.deleted_messages`): it is never stored again, and `Checks.restored` removes it at once.
- **An edit is stored like a message,** because its event holds the whole message. If a member's wish keeps an edit out
  before its message is stored, the ID is noted for 24 hours (`kept_out_edits`): older words that are still on their way
  are then stored hidden, and Discord is asked for the message.
- **A channel off the list** takes no new message, whoever brings it. What is stored still gets edits and deletions.
- **Keys on first sight.** A member's data key is made with their first stored item. Two writers
  meeting a new member at once settle on one key (the partial unique index). Keys are cached unwrapped
  in memory only after their transaction commits.
- **Files follow their rows.** Attachments are sealed with the author's key and written to the blob
  volume under the SHA-256 of the ciphertext (`ab/cd/<hash>.bin`, temporary file, then rename; any
  other path is refused). Files whose rows are dropped are queued in `blob_garbage` in the same
  transaction and removed after the commit; a file that can't be removed stays queued for the next
  sweep. Files left by a failed write are removed at once, and files left by a crash before commit
  are swept as orphans once they're older than an hour. Files over the size cap, or not the size
  Discord reported, keep their metadata only.
- **A commit's outcome can be unknown.** If the connection fails before the commit is sent, nothing was
  written and the files go at once. If it fails while committing, the write may have happened, so the
  files stay and `CommitUnknownError` is raised; the orphan sweep settles it. Then call the method
  again on a new connection; a test repeats every writing method after such a commit. (Repeating
  `apply_retention` can log a run twice.)
- **A newer version replaces the text.** A backfilled message with a later `edited_at` than the stored
  one replaces it; the same or an older version changes nothing.
- **Time limits.** Waiting for a lock ends after 10 seconds and a whole write after 5 minutes, well
  below the hour after which an unreferenced file counts as an orphan. Early markers, and the notes
  of edits that a wish kept out, are forgotten after 24 hours.
- **A file that can't be fetched** has a state and a reason from a fixed list. It is asked for again after
  1 hour, 1 day, 7 days and 30 days, then only when the operator asks (`retry_files`). A deleted file is
  never asked for again; one over the size cap once the cap is raised.
- **What is never read later:** words from an opt-out, also after opting in again. A message counts by when
  it was written *and* when it was last edited; a thread's name by when the thread was started. A stored
  message keeps the text it had until its member edits it while out; then that is removed (next point).
- **Edited while opted out: the old words are removed for good** (the owner's decision). If a member edits a stored
  message and the new words may not be kept, because they had opted out, the old ones may be what they wanted gone. So
  the text, its link previews and its files are deleted, and nothing brings them back. The message keeps its place, its
  time and its author's mark, and is shown as **"[text removed: edited by the member]"**. `rights.withheld` holds its ID
  and nothing else, not when it was edited; `read_message` returns only `{"withheld": True}`. Never for a bot.
  - **What counts as an edit:** only a version that was understood, by the same author, with an edit time of Discord's
    later than the stored one, **and** with other words or files. That is compared in memory, link previews left out, and
    nothing is stored about it. So pins, flags and previews remove nothing, even if Discord should move the edit time
    for them, and no moderator can erase a member's words by switching their previews off. An event that nobody
    understands, or whose content the bot couldn't see, only hides the message until Discord was asked. So what is
    removed here is never anything Discord still has. Emptying the message counts as editing it.
  - That also counts for an edit from before the opt-out that the archive learns of too late.
  - **Coming back** restores nothing. Only a version edited after the member's latest opt-in brings words again. Any
    other is dropped, also one that arrives late or is read again: what was written while they were out stays out.
  - **Backups:** older archive backups still hold the sealed words until they age out. After a restore they are
    hidden at once, and `Checks.restored` removes them again. The ID outlives a deleted message for that reason. Should
    the rights backup be older than the archive, a stored message without words counts as one of these.
- **The name of a thread started from a message** often has the message's words, whoever started the thread. So the
  thread has no name, shown or stored (`is_nameless`), **while that message's words are removed as above**, and for good
  **once the message was deleted or its member erased**. Books show a neutral title; the thread's own messages stay. A
  removal by retention is nobody's wish and takes no name. A post in a forum keeps its title, because that is a text of
  its own; it is hidden only while its message is.
  - When the member is back and has edited again, the thread may have a name again, but the one it has may still say old
    words. So the first name read after that is kept sealed but not shown, and the next one that differs is shown.
  - Each of these events counts (`name_hidings`), so a list of channels asked for before it changes nothing.
  - An archive backup from before doesn't know this; `rights.hidden_names` does, and `Checks.restored` hides the name
    again.
  - A thread that was renamed while its starter is out loses its name, until it is saved again after the opt-in.
  - After retention removed a message, nobody knows whose it was. If its member is erased then, the name stays.
- **What was posted while a channel was off the admin's list** is passed over: a gap, from when a run last
  confirmed the channel as listed to when a run first saw it listed again. Both times are Discord's, never
  this machine's. It holds for the channel's threads too, except those listed by their own ID. What was
  posted before the gap and not read yet is read as usual. Every report names every gap.
  A channel isn't put back if Discord's time isn't later than when it was last seen listed, and a run ends if
  Discord's time and this machine's clock are more than an hour apart: a wrong time, once stored, would let in
  what was posted meanwhile. Within that hour one thing can still go wrong: opt-out times are this machine's, edit
  times Discord's. If this clock runs ahead, an edit made just after an opt-out can look older than it. (An archive from before migration 0004 has no such time: a channel that was off the
  list then has no gap when it is put back.)
  That a channel is off, and since when, is kept in `rights` (`rights.off_list`), so an old archive backup can't undo it.
  `read_passed_over` marks a gap to be read after all; it goes once a run has read the channel and every
  thread it covers (those known to be public). A public thread's gap is asked for with its channel. A deleted
  channel has no gaps. A message that is already stored still takes a newer text, gap or not. An answer without
  Discord's time counts as no answer.
- **A blank message proves nothing** by itself. Without the message content intent Discord sends messages without
  text, embeds or files. The store takes a blank message, or a blank version of a stored one, only if the
  caller made sure that the intent was there (`content_known`). Then the member really emptied it, and the old
  words go. The backfill asks before and after reading a page with a blank message; if the intent is missing,
  the run ends and the cursor stays in front of that page. Messages Discord writes itself (joins, pins, boosts)
  are blank by nature and don't count. Capture and store decide this in one place (`icearchive.model.is_blank`).
- **What isn't kept is named.** A forwarded message, a poll, a sticker or buttons leave only that word in the sealed
  content (`left_out`). A forward's words belong to someone Discord doesn't name. A poll's result quotes the poll,
  so it leaves "poll" too. The message Discord posts when a thread is started or renamed is stored without its text:
  that is the thread's name, which can quote anybody, and it is kept with the thread only (`channel_name`).
  Nothing is kept of what an automatic moderation note says either: it can quote what was blocked.
- **A message in a shape nobody understands** is counted (`messages_refused`) and passed. With three on one page,
  or in a row across pages and channels, Discord's format has rather changed: the channel stops in front of that page and is reported as failed, and the
  next channel goes on. A malformed entry in the list of channels is named (`channels_malformed`), and never taken
  for a deleted channel; its listed threads are reported as failed, not as missing. Fields Discord added are named in the report (`unknown_fields`): their names, no values.
- **A message that was passed is remembered** (`refused_messages`: its ID, its channel, a time), whether nobody
  understood it or the database refused it. That happens in the step that moves the cursor. Every report names it
  (`messages_not_stored`) until it was read properly, was deleted, or is past the retention.
- **If the refused message is stored in an older version,** that text is out of date, and perhaps what its member
  wanted gone. In the same step it stops being shown (`is_hidden`, together with its files and the name of a thread
  started from it). The report names it apart (`messages_outdated`). It is shown again
  once a page that was asked for long enough **after** the refusal has it in a proper shape (`read_at`, by the database's
  clock; 5 seconds, because Discord's answers may lag); not because a check ended. A page asked for earlier takes nothing back, and an event never does: it may
  have waited in the queue and be older. What it brings is stored but stays hidden, and Discord is asked for the message.
- **One question instead of a check:** what an event refused is asked for by itself, once per event (`Checks.to_ask`).
  With more than 20 of one channel waiting, the channel owes a check instead.
- **Accepted limit:** a member who is out edits a message that a thread was started from, and that version is
  malformed. Nobody knows it was theirs to hide, so no mark is made. Once their next edit after opting in was read,
  the thread's old name shows again.
- **A newer version that isn't stored** because the message is past its retention hides the old one until the
  retention removes it. When a channel is deleted, its hidden messages stay hidden until each one is removed.
- **An event nobody understands** isn't an error, which would end the stream, but says what is certain
  (`NotUnderstood`), and `Checks.unclear` acts on it: the messages it names are hidden and asked for, also if the event
  was a deletion. If it names none, its channel owes a check; if nobody can tell the channel, every one does. In a bulk deletion the usable IDs are
  deleted, and the channel owes a check for the rest (`incomplete`).
- **An entry without an ID in the list of channels** could be any channel that seems to be missing. The run goes on,
  and no channel counts as deleted in it.
- **One reader at a time** (`claim_reading`): two could each move the cursor past what the other hasn't
  stored yet.
- **The orphan sweep refuses** when no file is recorded but the volume holds some: that looks like the
  wrong database.
- **Lock order:** member, message, then rows, several messages in ascending ID order. Retention and
  channel deletion work in batches of 500, because each message costs a lock; an erasure works on
  whole sets under the member's lock.
- **A deleted channel** (`redact_channel`) is marked first, which waits for writes in flight to it and
  its threads and refuses later ones, new threads included; then its messages and its threads' are
  redacted. If that is interrupted, `finish_deleted_channels` does the rest at start-up. Only for a
  certain deletion, never for a channel that can't be read. A channel that isn't stored is reported,
  so the caller doesn't store it afterwards. `save_channel` says "deleted" and "the thread's channel
  isn't stored yet" as two different answers, and a message of a channel that isn't stored raises
  `ChannelNotStoredError`: neither may be taken for a deletion.
- **A thread needs its channel stored first**, and its name is left out until its starter is known as a
  person: a bot's thread can be named after a member ("help-…"), and nothing would remove that name
  with the member's data. It's also left out for an unlisted private thread. A name changed by a
  moderator is sealed under the starter's key too, so it stays if only the moderator is erased.
- **Mentions** in thread names and attachment descriptions become pseudonyms, as in messages.
- **Retention on a channel covers its threads:** their messages, and the names of threads started before
  the cutoff. A message already past it is never stored. If an admin lengthens the retention or turns it
  off, a thread's name can come back when the thread is saved again; removed messages stay removed, and
  a finished backfill doesn't go back for messages it left out.
- **The redactions of one erasure show only the day** (UTC) in `redacted_at`, not one exact time that
  would mark them as one person's. So `redacted_at` can lie before a message's own time that day.
- **An erasure reaches every writer's memory:** each forgets its cached keys at its next write or
  periodic sweep.
- **Errors say little.** Database errors surface as `StoreError` with only the SQLSTATE, and the data
  records' `repr` shows IDs only, so no member's words or values reach a log.

## Members' rights decisions (the owner, 31 Dec 2026)

The coordinating session's review proposed the most protective option for five members'-rights
questions, and the owner kept all five ("Keep all five", 31 Dec 2026). Each sits behind a single setting
(`[capture]` in the settings file, `icearchive.policy.CapturePolicy`) or a single function, so a later
change touches one place.

| Question | Decided | Where |
| --- | --- | --- |
| Edited messages: keep earlier versions? | No: only the latest text is kept. Earlier versions aren't archived | `capture.keep_edit_history` (false) |
| An attachment removed by an edit | Removed here too, file included | `Archive._record_edit` |
| An erased member mentioned in others' messages | Mentions are stored as keyed pseudonyms, never the ID or a name, so erasure breaks the link inside the store. Someone holding both the secret pepper and the member's Discord ID could still recompute the pseudonym. Words of theirs that others quoted stay, as part of the other member's message | `Keyring.mention`, `pseudonymize` |
| Bots and webhooks | Not captured: they can repost an excluded member's words | `capture.capture_bots` (false) |
| Restoring an old backup | Exclusion lists live in the `rights` schema, backed up apart from the archive; the newest opt-out and erasure lists always win over a restored backup; capture never starts without them | *Backups*, `Archive.check_rights` |

## What an opt-out does

**Settled (built):**

- From the moment the opt-out commits, none of the member's new messages, edits, profile snapshots or
  files are stored. An edit to one of their earlier messages isn't stored either, and the
  version from before is removed: "[text removed: edited by the member]" (*Edited while opted out*, above).
- Deletions still apply: a message the member deletes on Discord becomes a redaction record, opted out
  or not.
- The lists hold only a keyed hash, never the Discord ID. Opting back in removes the entry; an erasure
  can't be undone.

**Open, parked for the owner** (members' rights; the recommendations are mine):

1. **Messages stored before the opt-out.** Recommendation: they stay unless the member also asks for
   them to go, and the opt-out command offers that in the same step ("stop archiving me" or "stop and
   erase what's stored").
2. **Replies and quotes by others that contain the member's words.** *Quoted words stay (the owner,
   31 Dec), as part of the other member's message.* Still open: whether a reply to a message that isn't
   in the archive shows as a reply to "a message not in the archive" (recommended), and whether a member
   can ask for a specific quote to be removed as a moderator redaction (recommended).
3. **Mentions of the member in others' messages.** Recommendation: books never print Discord IDs. A
   mention of an opted-out or erased member shows as "@a member", without a name.

## Backups

Three backup streams, with different retention. This is what makes erasure reach the backups, and
what stops an old backup from bringing an excluded member back
(decided 17 Dec, `by claude`, veto open).

| Stream | Holds | How | Retention [assumption] |
| --- | --- | --- | --- |
| Archive | Every schema except `keystore` and `rights`: ciphertext, metadata, redaction records; plus the blob volume. Not the rows of `kept_out_edits`: they concern members who want nothing kept, and a restore compares every channel with Discord anyway | Logical dump, `pg_dump --exclude-schema=keystore --exclude-schema=rights --exclude-table-data=public.kept_out_edits` | Bounded: **35 days** |
| Keystore | Only `keystore` (wrapped data keys) | Logical dump, `pg_dump --schema=keystore` | Short: **7 days** |
| Rights | Only `rights` (exclusion lists, check values, IDs of messages edited while opted out, hidden thread names, gaps) | Logical dump, `pg_dump --schema=rights`, after every change and daily. A mark made by capture counts as a change; marks may be collected, for an hour at most | Keep the newest; **a restore always uses the newest**, never one matching an older archive |

Rules:

- Backups are logical dumps only. No physical base backups, WAL archiving or point-in-time recovery,
  because those copy the keystore along with everything else.
- The KEK is kept apart from both streams. A wrapped key is useless without it, but the erasure promise
  below doesn't rely on the KEK staying secret.
- Restoring needs both streams: the latest keystore dump with an archive dump no newer than it. A data key
  created after that keystore dump is lost, along with the content sealed under it. Take the keystore
  dump at least as often as the archive dump.

- `icearchive rights init` refuses a store that already holds data but has no exclusion lists, and says to
  restore the newest rights backup.
- **After a restore, `Checks.restored()` hides every channel** until it was compared with Discord
  ([design](design/marks-and-restores.md)). The restore command will call it (Phase 3); until that exists, nothing
  does, and capture doesn't notice by itself that the archive was restored.
- **A mark ends with the backups** (`Archive.expire_marks`, daily once the engine has a schedule): when the message
  was removed, and the archive last restored, longer ago than `[backups] archive_days` plus three days. That setting
  is the age of the oldest backup that could still be restored.
- A restored archive still holds the rows of members erased since that backup, and single messages
  deleted since. The erasures must be applied again before capture starts (Phase 3's restore command,
  not built yet). Single deletions can't be: the backup's lifetime bounds how long that lasts.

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
