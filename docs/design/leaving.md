# Design: leaving the archive

Status: **approved 31 Dec 2026** by the coordinating session, the owner's veto open. Built with migration 0012. Points that
were decided while building are marked **(b)**.

**The owner's decision:** "When a member opts out, all of their data gets removed and redacted. Only a placeholder showing
*someone* said *something* should be present, to relieve confusion."

## 1. What goes, what stays

In one step, when the member is confirmed out (`Archive.opt_out`, `Archive.erase`; `remove_member` in the database):

| Data | Where | Afterwards |
| --- | --- | --- |
| Text, link previews, files and their names | `messages`, `message_revisions`, `attachments`, file volume | deleted |
| Profile, Discord ID | `author_profiles`, `authors` | deleted |
| Their key | `keystore.author_keys` | destroyed. A random number and the day are left, not when it was made |
| Names of threads they started, or that were started from a message of theirs | `channels` | deleted |
| Mentions of them in what others wrote | inside the sealed text | read as "someone" at once; overwritten by `forget_mentions` (after the command, and with every check) |
| Replies to their messages | `messages.reply_to_id` | emptied, and not stored any more |
| Places where reading goes on, if that was a message of theirs | `capture_cursors`, `capture_checks` | moved to an entry beside it; a little is read twice |

**No record of the removed messages is written** (until now: `redactions`, reason `member_erasure`): the same day and reason
would show which ones belong together.

**Stays:** one row in `rights.leavers`: a keyed hash of their Discord ID, whether it is for good, when they came back, and
whether others' mentions were overwritten. And the placeholders.

**Exceptions,** where an ID of theirs can remain:

- A thread has the ID of the message it was started from. Without it the others' messages in it couldn't be read.
- A message that was deleted before they left has its deletion record: channel, ID and time. Nobody knows any more whose it was.
- A message deleted on request stays on that list, so that it stays deleted.
- The note of a deletion seen early holds an ID and not whose it is. It goes after about a day.
- So does the note of a message nobody understood. It goes once the message can be read, or was deleted. Every check asks again,
  so that is usually soon. But as long as Discord's answer can't be read either, or the channel can't, the number stays. It has
  no fixed end: the next check would find the same message, note it again, and until then no report would say that it is missing.
- A reply that was read before the message it answers holds that message's ID. If its author leaves in between, nothing says
  whose it is; the ID goes once the archive comes to that message. It stays if that never happens: because the message was
  deleted before, or because the channel was taken off the list. An ID is only kept if the message is stored, has a record, or can still be taken.

**The ruling behind this** (coordinating session, 1 Jan 2027, the owner's veto open): where the archive can't know whose
message it was, its number may stay. Where it does know, it goes when the member leaves.

**Logs** name the channel, the reason and how many, and no message or file by its ID. Only at the level DEBUG, which somebody
has to switch on, they say which one it was. (A thread has the ID of its first message, and is named like a channel.)

**For a short time in memory:** what they wrote just before leaving can still wait in the program to be written, normally for
moments and never longer than an hour. At its turn it is refused. It is never stored or logged, and the container makes no
memory dumps.

## 2. The placeholder

"Someone wrote something here." One row in `someone_wrote`: **the channel, and the entry it comes after.** An entry is a stored
message or a deletion record; 0 is the channel's beginning. No ID, time, number or author of theirs.

- Several in a row are one. That also hides how many there were, and whether it was one person or two.
- The same for what they write after leaving: the place is noted, the rest dropped. Nothing for what Discord writes itself
  ("joined the server"), for bots, for deleted messages, and where the channel takes nothing (off the list, a gap, past its
  retention).

**What it hangs on can go:**

| | The placeholder |
| --- | --- |
| its author leaves, too | moves to the entry before that, and becomes one with theirs; at the latest to the beginning |
| it is deleted, by anybody, or by retention | stays: the deletion's record is an entry, too |

Whoever moves or adds one holds `lock_places()`. So it never hangs on nothing, and never vanishes.

**A message that comes late beside a placeholder (b).** Nothing stored says on which side it belongs; only Discord knows.

- An event, and reading forwards, only **add** the placeholder that is missing, at the entry before.
- Whoever reads **backwards** (the backfill, a check) sees both, and makes that stretch exactly what Discord shows
  (`_settle`). A placeholder is only taken away where the answer was sure to know of everything: the entry after it is in the
  answer, or is older than it. So never at the channel's end, nor before an entry above it was read. And never beside a
  message that nobody understands, because that could be theirs.
- So until the next check (after every stop, and within 7 days) a placeholder can stand on the wrong side of a late message.

**No ID while a channel is read for the first time (b).** Reading goes from new to old, so what a message comes after isn't
known yet. The plan was to keep its ID until the channel is finished. But a channel may never be: it is deleted, taken off the
list, or can't be read any more. Instead the placeholder stands at the best place there is, and moves on with every page. Where
reading goes on is kept in memory (`Edge`); after a stop it begins at the last stored message.

**Places where reading goes on (b)** are only ever stored messages, deletion records and bots' messages. Of any other message,
such as one in a channel off the list, the ID would stay behind when its author leaves later, and nobody could tell whose it is.

**What can't be avoided:** a placeholder shows *where* somebody wrote. Whoever can open that place on Discord sees who it was. In
a small server members may guess. The time lies between that of the entries around it.

## 3. Opt-out, erasure, coming back

One path, one list, one flag (`for_good`). The only difference is the right to come back.

**Coming back** counts for messages written after it, by the time Discord gives them. Everything older is refused for good,
also when it is edited later; so no message has to be remembered for that. The command takes the database's clock until it has
Discord's.

## 4. Thread names

A thread has the ID of the message it was started from, and often its words as a name. **It has a name only while that
message is stored.** A trigger drops the name with the message, so no way of removing one can forget it. A post in a forum
keeps its title until its starter leaves: that is a text of its own.

- A thread that was started without a message can't be told from one whose first message the archive doesn't have. Both get a
  neutral title until the test server has answered.
- **After a removal by retention the name goes, too (b).** Keeping it needed a mark that says why the message is gone.
- Nothing is counted any more, and no list of hidden names is kept.

## 5. After a restore

`Checks.restored()` removes everybody on the newest list again, before anything else, and mentions are overwritten again. Then
every channel stays hidden until it was compared with Discord ([restores](marks-and-restores.md)).

A thread's restored name that wasn't read again by the end of its check is dropped.

## 6. What the judge demands

`tests/store_model.py`, asked after every write and at the end:

1. Nothing holds an ID of somebody who is out, or of a message written before its member left or came back. Exceptions: section 1.
2. In the end exactly one placeholder wherever they wrote between two entries of others, and none elsewhere. Meanwhile, a
   placeholder there was a reason for doesn't vanish, and none hangs on nothing.
3. Placeholders tell nobody apart: the same story with two members swapped gives the same rows.
4. After coming back only what was written since is shown.
5. A name is stored only while the first message is.
6. After a restore all of it holds before anything is shown.
7. Unchanged: deletions, versions nobody understood, lists, late answers.

Each has a scenario, and a deliberate break that it notices (`tests/breaks.py`).

## 7. Accepted

- Somebody who left writes while the newest messages of a channel are on their way for the first time. Their placeholder
  then stands before those messages and not after them, until the channel is caught up or checked. If a message of somebody
  else who left is among those on their way, it can be missing for as long.
- A member who is out deletes an old message on Discord: the placeholder stays until the channel is checked. Nothing tells
  which one it was.
- A message of theirs is deleted here on request and was the channel's last: the placeholder stays until something newer is
  there and the channel is checked. The same if somebody who left also wrote there while the channel was off the list, as
  nothing is read from that; also if the placeholder was for a message further up, from when nothing in between was stored:
  that one stays for as long as the message beside it is on Discord, and no check ends it. At the request, the store can't
  tell whether somebody else's place is the same one. A check sees who wrote, but keeps a placeholder at the channel's end,
  because a message newer than Discord's answer could stand there. A count or a time would settle it. But a count or a time
  would say something about the person who left, and a placeholder that stands a little too long says nothing about anybody.
- While a channel is off the list, the archive chooses not to note what happens to messages it doesn't have: that would be a
  list of messages from channels nobody wants archived. What was posted in the gap isn't taken afterwards, so that shows
  nothing old. Two cases are left where the message can still be taken: it was posted before the gap and not stored, or the
  operator asked for the gap to be read. If it was edited in the gap, or deleted in an event nobody understood, and the event
  of its first version then arrives again, the old version shows: until the channel is read, or the next check if it was
  deleted. With the start as planned it can't happen: the list changes only with a start, no event outlives one, and every
  start owes a check.
- Members erased before this was built get the same placeholders for what is read from now on. Nobody real was.
- Words of theirs that others typed or quoted stay, and so does their name where somebody typed it out.
