# Design: when marks end, and what a restore hides

Status: **approved 31 Dec 2026** by the coordinating session, the owner's veto open. Built on migration 0009.

**Changed by migration 0012** ([live capture](live-capture.md), sections 5 and 6): the old words of a message on this list
are removed, not hidden, and a restore removes them again at once. The thread has no stored name meanwhile.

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

**The setting:** `[backups] archive_days = 35`. It is the age of the oldest backup that could still be restored. If it
is too small, a restore can show words that a member replaced. An unknown key in `[backups]`, or an unknown section, is
an error, because a misspelt one would silently mean 35; without any setting `config check` names the 35. Lower it only
once the older backups are gone. Raising it later doesn't bring back marks that already ended, so set it before the
first real message (for the operator's guide, too).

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

It also notes the time (`restores`), for the table above. The latest one counts. A second restore may bring back an
older `restores` table, or none; because `restored()` adds its own time, that only makes the marks end later, never
earlier.

`is_hidden` covers it, so text and files need nothing new. `read_message` says `until_checked`. A thread's name is
hidden too, by its own channel. Messages stored during that time are hidden with the rest;
their files are fetched and stored as usual.
A channel that can't be read stays hidden; `status` shows since when it has been owed a check.

## 3. Hidden thread names

A thread started from a message often has its words as a name. That name stays hidden until the thread is renamed, also
when the mark is gone. Only the thread's row in the archive says so, and a backup from before doesn't know.

`rights.hidden_names` keeps the thread's ID, **how often its name was hidden**, and the day it last was. The thread's own
row keeps the same count (`name_hidings`), also after a rename. Both are set by trigger; a new hiding counts one more
than the higher of the two. `Checks.restored()` compares them:

| The backup is from | Its row has | The name |
| --- | --- | --- |
| before it was last hidden | a lower count | is hidden again, **and the stored name goes**. The next save stores the current name, still hidden; only a rename after that shows it |
| after that, before a rename | the count | is hidden; the row says so itself |
| after the rename | the count | shows once the check is done, and its message is no longer marked |
| before the thread was stored | no row | is hidden when the thread is saved again, until it is renamed |

Why the stored name goes: it may be older than the one that was hidden. Then the hidden one would look like a rename,
and be shown.

A count and not a time: two hidings can fall on one day, and a clock can be set back. And the time would say when a
member edited their message, which the privacy policy draft promises not to keep.

**When it ends:** every backup from after the name was hidden knows that itself. So a row is needed only as long as an
older one could be restored: the later of its day and the last restore, plus the backups' lifetime and three days.
It doesn't matter when the name leaves the store, or how.

**Limits that hide too much,** always until the thread's next rename:

- A thread that was renamed after the backup was made: whether its name is the one that was hidden can't be known. The
  same if the backup doesn't hold the thread.
- A restore that hides a name counts as a hiding. So a backup made before it, but after a rename, looks older, too.
- A thread that later got its old name back stays hidden after a restore.

`Checks.restored()` also copies counts that are higher in the archive to `rights`, because the rights backup can be the
older one. So rows that had ended come back, for the same time again.

**Limits that show too much** (accepted):

- Two different hidings can have the same count, if one was lost with a late rights backup and the next one gets its
  number. That needs a hiding, a rename and an archive backup within that delay, and then two restores.
- After a restore of a backup from before the thread was stored, the thread isn't listed for as long as its row lasts (38
  days). The row ends, and when the thread is listed again its old name is shown. Keeping such rows until the thread
  comes back would keep those of deleted threads for ever.
- Without any restore: a thread is renamed to the words of its message, and the archive hasn't noticed that when the
  message is marked. It hides the name it knows, and then takes the quote for a rename. Reading the list of channels
  regularly keeps that time short. Two cases stay whatever else is done: a thread that wasn't in the list and comes back
  later under the quoted words, and one renamed after the list was read. A time for when a name was read doesn't help
  there: that reading really is later than the hiding.

**A row can outlast its message's mark:** a restore counts as a new day, and a thread can be first stored after its
message was removed, while the mark is still there. The privacy policy draft names both.

## Not here

- The restore command, erasing listed members again, and refusing to start on a restored archive that hasn't seen
  the command (Phase 3). Until then nobody calls `restored()`.
- Profiles belong to no channel. An older name can be stored after a restore until the member's next message is read.

## Decided

- `restores`, which holds nothing but times (coordinating session).
- Three days, not one, and the later of record and restore (coordinating session, after the review of icearchive#16).
- A check that was running in the backup starts again (coordinating session).
- `rights.hidden_names` (coordinating session). It keeps when a name was hidden, not when it left the store: then no
  row can stay for ever, and nothing that removes a name has to report it (claude). A count for the comparison and
  only the day, and a restore empties the names it hides (coordinating session, after the review of icearchive#18).
