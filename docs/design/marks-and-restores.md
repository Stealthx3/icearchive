# Design: when marks end, and what a restore hides

Status: **approved 31 Dec 2026** by the coordinating session, the owner's veto open. Built on migration 0009.

**Promise.** The number of a withheld message is kept only while an archive backup can still hold its old words.
After a restore, nothing of a channel is shown before the channel was compared with Discord.

## 1. When a mark ends

`rights.withheld` keeps a message's ID so that no backup can bring its old words back. A mark is needed as long as
the message is stored, or an archive backup from before its removal exists.

`Archive.expire_marks(backup_days)` deletes the mark of a message that isn't stored, if

| The message | and | Why that is enough |
| --- | --- | --- |
| has a redaction record | it is older than the backups' lifetime plus a day | every backup that holds the message is older than the record |
| has none | the last restore is longer ago than that | only a restore of a backup from before the message was stored leaves such a mark. The backups that hold the message were made before that restore |

The extra day: an erasure's records hold only the day, so they can look up to 24 hours older than they are.
Deleting a mark shows nothing: a thread's hidden name stays hidden by itself (`name_hidden`).

**The setting:** `[backups] archive_days = 35`. It must be at least what the backup service really keeps. If it is
too small, a restore can show words that a member replaced. An unknown key in `[backups]` is an error, because a
misspelt one would silently mean 35. Lower it only once the older backups are gone. Raising it later doesn't bring
back marks that already ended, so set it before the first real message (for the operator's guide, too).

**The job** runs daily with the orphan sweep and the retention (schedule: with the live engine). So a mark is gone
at the latest two days after the backups are: 37 days with the default. The privacy policy draft says so.

## 2. What a restore hides

`Checks.restored()` is called once by the restore command (Phase 3), after the data is in place and before anything
else. In one step, for every channel and thread that isn't deleted:

- it is hidden (`capture_checks.restored_at`), until a check that began after the restore is finished;
- it owes a check;
- **a check that was running in the backup starts again from the newest message.** Its stored position would skip
  everything above it, and that is where the newest deletions are.

It also notes the time (`restores`), for the second row of the table above. The latest one counts. With none noted,
such a mark stays. A second restore may bring back an older `restores` table, or none; because `restored()` adds its
own time, that only makes the marks end later, never earlier.

`is_hidden` covers it, so text and files need nothing new. `read_message` says `until_checked`. A thread's name is
hidden too, by its own channel. Messages stored during that time are hidden with the rest;
their files are fetched and stored as usual.
A channel that can't be read stays hidden; `status` shows since when it has been owed a check.

## Not here

- The restore command, erasing listed members again, and refusing to start on a restored archive that hasn't seen
  the command (Phase 3). Until then nobody calls `restored()`.
- Profiles belong to no channel. An older name can be stored after a restore until the member's next message is read.

## Decided

- The second row of the table, and `restores`, which holds nothing but times (coordinating session).
- A check that was running in the backup starts again (coordinating session).
