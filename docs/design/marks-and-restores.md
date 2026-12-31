# Design: when marks end, and what a restore hides

Status: **approved 31 Dec 2026** by the coordinating session, the owner's veto open. Built on migration 0009.

**Promise.** The number of a withheld message is kept only while an archive backup can still hold its old words.
After a restore, nothing of a channel is shown before the channel was compared with Discord.

## 1. When a mark ends

`rights.withheld` keeps a message's ID so that no backup can bring its old words back. A mark is needed as long as
the message is stored, or an archive backup from before its removal exists.

`Archive.expire_marks(backup_days)` deletes the mark of a message that isn't stored, once the **later** of these two
is longer ago than the backups' lifetime plus three days:

| | Why it counts |
| --- | --- |
| the message's redaction record | until its removal, every backup held the message |
| the last restore | it may have brought the message back, into newer backups too; and a second restore can bring back the old record, or none |

With neither, the mark stays.

**The three days** (`BACKUP_MARGIN`), one for each:

- an erasure's records hold only the day, so they can look up to 24 hours older than they are;
- a backup service cleans up once a day;
- a backup shows the data as it was when the dump began, but its age counts from when it was finished.

Deleting a mark shows no message, and a thread's hidden name stays hidden by itself (`name_hidden`), also after a
restore (section 3).

**The setting:** `[backups] archive_days = 35`. It is the age of the oldest backup that could still be restored. If
it is too small, a restore can show words that a member replaced. An unknown key in `[backups]`, or an unknown section,
is an error, because a misspelt one would silently mean 35; without any setting `config check` names the 35. Lower it only once the older backups are gone. Raising it later doesn't bring
back marks that already ended, so set it before the first real message (for the operator's guide, too).

**The job** runs daily with the orphan sweep and the retention (schedule: with the live engine). So a mark is gone
at the latest 39 days after its message, with the default: 35, the three days, and up to one until the job runs. A
restore can make it that long again. The privacy policy draft says so.

## 2. What a restore hides

`Checks.restored()` is called once by the restore command (Phase 3), after the data is in place and before anything
else. In one step, for every channel and thread:

- it is hidden (`capture_checks.restored_at`), until a check that began after the restore is finished;
- it owes a check, unless it was being deleted in the backup: then it stays hidden while its messages go;
- the name of a thread is hidden for good again if the message it was started from is marked, because the backup may be
  from before the mark;
- **a check that was running in the backup starts again from the newest message.** Its stored position would skip
  everything above it, and that is where the newest deletions are.

It also notes the time (`restores`), for the table above. The latest one counts. A second restore may bring back an older `restores` table, or none; because `restored()` adds its
own time, that only makes the marks end later, never earlier.

`is_hidden` covers it, so text and files need nothing new. `read_message` says `until_checked`. A thread's name is
hidden too, by its own channel. Messages stored during that time are hidden with the rest;
their files are fetched and stored as usual.
A channel that can't be read stays hidden; `status` shows since when it has been owed a check.

## 3. Hidden thread names

A thread started from a message often has its words as a name. That name stays hidden until the thread is renamed, also
when the mark is gone. Only the thread's row in the archive says so, and a backup from before doesn't know.

`rights.hidden_names` keeps the thread's ID and **when its name was hidden**. The thread's own row keeps the same time
(`name_hidden_at`), also after a rename. Both are set by trigger. `Checks.restored()` compares them:

| The backup is from | Its row has | The name |
| --- | --- | --- |
| before it was hidden | no time, or an earlier one | is hidden again, until the check finds that the thread has another name |
| after that, before a rename | the time | is hidden; the row says so itself |
| after the rename | the time | shows once the check is done, and its message is no longer marked |
| before the thread was stored | no row | is hidden when the thread is saved again, until it is renamed |

**When it ends:** every backup from after the name was hidden knows that itself. So a row is needed only as long as an
older one could be restored: the later of its time and the last restore, plus the backups' lifetime and three days.
It doesn't matter when the name leaves the store, or how.

**Limits,** each on the safe side:

- In the last row of the table, a thread that was renamed in the meantime is hidden, too, until its next rename.
- A thread that later got its old name back stays hidden after a restore.
- If a thread is first stored after its message was removed, but while the mark is still there, its row ends up to 38
  days later than the mark.

## Not here

- The restore command, erasing listed members again, and refusing to start on a restored archive that hasn't seen
  the command (Phase 3). Until then nobody calls `restored()`.
- Profiles belong to no channel. An older name can be stored after a restore until the member's next message is read.

## Decided

- `restores`, which holds nothing but times (coordinating session).
- Three days, not one, and the later of record and restore (coordinating session, after the review of icearchive#16).
- A check that was running in the backup starts again (coordinating session).
- `rights.hidden_names` (coordinating session). It keeps when a name was hidden, not when it left the store: then no
  row can stay for ever, and nothing that removes a name has to report it (claude).
