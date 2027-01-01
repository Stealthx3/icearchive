# Design: what a restore hides

Status: **approved 31 Dec 2026** by the coordinating session, the owner's veto open. Built on migration 0009.

The first version also said when the marks of withheld messages end, and kept a list of hidden thread names. Both went with
migration 0012: nothing of a member who leaves is stored any more, so nothing of it has to be marked ([leaving](leaving.md)).

**Promise.** After a restore, nothing of a channel is shown before the channel was compared with Discord, and nothing of
anybody who left.

`Checks.restored()` is called once by the restore command (Phase 3), after the data is in place and before anything else:

- everybody on the newest list in `rights` is removed again, with what they wrote until they came back, and placeholders stand
  there. What was deleted on request goes again, too;
- every channel and thread is hidden (`capture_checks.restored_at`) until a check that began after the restore is finished;
- each owes a check, unless it was being deleted in the backup: then it stays hidden while its messages go;
- **a check that was running in the backup starts again from the newest message.** Its stored position would skip
  everything above it, and that is where the newest deletions are;
- a key from before somebody left and came back is destroyed again. An older backup of the keys can bring it back, and it
  would open older backups of the archive. So this is for a restore of the keys alone, too;
- others' mentions of people who left are to be overwritten again. Until then they are read as "someone".

`is_hidden` covers it, so text and files need nothing new. `read_message` says `until_checked`. A thread's name is hidden by
its own channel's check and by the message it was started from. If it wasn't read again by the end of the check, it is dropped,
because it may be an old one. Messages stored during that time are hidden with the rest; their files are fetched and stored as
usual. A channel that can't be read stays hidden; `status` shows since when it has been owed a check.

**The setting** `[backups] archive_days = 35` is the age of the oldest backup that could still be restored. The commands for
members name it. An unknown key in `[backups]`, or an unknown section, is an error, because a misspelt one would silently mean
35; without any setting `config check` names the 35.

## Not here

- The restore command, and refusing to start on a restored archive that hasn't seen it (Phase 3). Until then nobody calls
  `restored()`.
- Profiles belong to no channel. An older name can be stored after a restore until the member's next message is read.
