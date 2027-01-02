# Design: live capture

Status: **approved 31 Dec 2026** by the coordinating session after a review, the owner's veto open; this version holds the
review's changes. Details section 2 of the [live engine's design](live-engine.md) and replaces it where they differ.
Numbers marked * are assumptions.

**Promise.** Whatever order things arrive in, the archive ends up as if they had come in the right one. Words that the
archive was told are replaced or deleted aren't shown any more, even if it couldn't take in what replaced them.

## 1. Who does what

| | Does | Never |
| --- | --- | --- |
| **The writer** (own database connection) | writes events to the store | asks Discord anything; moves a cursor |
| **The reader** (one, as today) | all that asks Discord: single messages, channel list, catching up, checks, backfill; and the jobs, between two pages | writes from an event |
| **The file worker** (own connection) | fetches files of messages already stored | holds up the other two |

They meet only in the store, which decides inside one write, with the message locked. **So no order between event, check
and backfill is needed:**

| They disagree about | What decides | |
| --- | --- | --- |
| whether the message exists | the deletion, always. Its record, or an early marker, refuses every later version | built |
| whose wish counts | the opt-out or erasure in the store at the moment of the write, not of the event | built |
| the text | Discord's later edit time. An equal one changes nothing | built |
| whether a refused message can be shown again | the time read (section 3). An event never does it | built, without the margin |
| a thread's name | whether the message it was started from is stored ([leaving](leaving.md), section 4) | built |

Somebody who left is refused by the time a message was written, so a page that was on its way changes nothing.

## 2. Every event

| Event | What happens |
| --- | --- |
| **New message** | `save_message`. The store itself refuses one that isn't stored yet if its channel isn't on the list, in the same write, beside the rule for gaps |
| **Edit** | also `save_message`: it is judged by when the message was written, so list, gap, opt-out and retention count. `save_edit` and `early_edits` know none of that, and go. This needs an event that **holds the whole message**. Until the test server confirms it, or when one doesn't, only the ID is noted, and the reader asks |
| **Deletion** | a stored message is removed, on or off the list. Otherwise an early marker (the ID, 24 hours). Markers expire between two pages and only while no older event waits, so none ends while something older is on its way. An event that has waited longer than an hour* (the longest pause) doesn't hold them back for ever: it counts as a stop, and what waits is turned into the two sets of section 4 |
| **Blank message**, without proof that the content could be seen | `save_message`, then as one nobody understands. |
| **Channel or thread deleted** | the reader confirms it as today. If it can't, it tries again with the next list |
| **Channel, thread or permission changed**, or an unknown channel | the content is dropped, and the list is read again. A channel is **saved first, then read**, so nothing dropped is missed. IDs seen and not chosen are remembered until the next list, so a private thread doesn't cause a new one with every message |
| **`Gap`** | every channel owes a check. Every channel on the list is caught up first, empty ones too |
| **5 minutes\* without a sign of life** from Discord, its heartbeat included; or without the database | every channel owes a check, before the connection is back. For the database it is the first thing written afterwards |

**Why the last row** (added 1 Jan 2027): nothing tells us of a deletion while the connection is broken, and the `Gap` comes
only when it is back. A book printed in between could hold a message that was deleted long before. A short break costs nothing.

**An event nobody understands, or one the store can't write** (but a deletion that was understood stays one: section 11):

- *It names a message:* its ID is noted (`refused_messages`), stored or not, **also if the event was a deletion**. If it is
  stored it is hidden; if a page brings it, it is stored hidden. The reader asks for just that message, once per event. If
  it can be read, it is shown; if it is gone, that is confirmed and it is removed; otherwise it stays hidden, and the next
  check tries again.
- *More than 20\* are waiting in one channel:* the channel owes a check instead. So a format change can't keep the reader
  from everything else.
- *It names nothing usable, or only part of a bulk deletion:* the channel owes a check; without a channel, every one.

The other places that owe a whole channel for one message (`_owe_if_refused`, `note_refused`, `advance_cursor`) change
likewise. `status` keeps the causes apart: not understood, text dropped, not written.

## 3. Discord's answers may lag

Asked right after an event, Discord may still answer with the old state. One margin, 5 seconds* until the test server has
answered, in three places:

- The store takes a refusal back only if the reading began at least that long **after** it.
- The reader begins nothing that answers for an event or a `Gap` before the margin is over.
- A check takes a message for missing only if it was stored at least that long before the reading began. **Otherwise one
  just written could look deleted, and removing it is final.**

An edit that was understood needs none of this: a stale page has the older edit time.

## 4. When writing fails, and when too much waits

**No text is ever tried again later.** A lock is tried a few times at once; then the ID is noted, and the reader reads the
message again. While the database is gone, the queue waits in its order.

What waits is bounded: 10,000 events* or 64 MB* of text. When it is full, **only the texts are dropped**. Two sets stay:
IDs of deleted messages, and IDs of edited ones (with their member, so that nothing is noted for somebody who left). They are
written before any later event: **deletions, then hidden IDs, then a `Gap`**, which brings back new messages. The sets are
bounded, too, at 1,000,000 IDs*. Beyond that they are dropped, the `Gap` stays, and `status` says so loudly.

The connection to Discord is never held up.

## 5. Thread names

A name is stored only while the message the thread was started from is, or for a post in a forum:
[leaving](leaving.md), section 4. This replaces counting how often a name was hidden.

## 6. A member's wish while an event waits

| Between arrival and write | Result |
| --- | --- |
| opt-out or erasure | not stored, also if it was written before. A new message leaves a placeholder ([leaving](leaving.md)) |
| opt-out and opt-in again | stored only if the message was written after the return, by Discord's time; an edit changes nothing about that |
| taken off the list | nothing new is stored; edits and deletions of stored messages still count |

**Deleted on request,** by a member or a moderator, while the message is still on Discord: its ID goes on a list in
`rights`. The store refuses what is on it, in the same write, for good; and `restored()` removes it again. So neither a
restore nor a later backfill brings it back. In the first version an ID stays on it for good, and the privacy policy says
so.

## 7. Start, work, stop

**Start,** in this order:

1. `owe()` for every channel: here and at a `Gap`, and no longer in `Check`. First of all, so that nothing looks healthy or
   is printed while Discord is out;
2. finish interrupted deletions, and take channels off the list;
3. connect, and wait until Discord says that events are coming;
4. the intent, both clocks, the channel list; save channels and names;
5. write events; the reader begins. No check begins earlier, so nothing between 1 and 3 is missed.

If Discord or the database doesn't answer, the engine waits and tries again. Without the intent nothing is read; when it
comes back, that is a `Gap`.

**The reader's next piece of work,** after every page: messages to read again, deleted channels, the channel list, jobs
that are due, catching up, checks, backfill. A check or list doesn't begin again before a pause as long as its last one
took: at least 10 minutes* and at most 1 hour* for a check, at least 1 minute* for the list. Only a start begins at once.

**Jobs.** When each last ran is stored, so a restart neither skips nor repeats them:

| Every | What |
| --- | --- |
| hour* | channel list (names, and `listed_at`, so a gap never reaches back further); `sweep`; `finish_deleted_channels`; `expire_early` |
| day* | `apply_retention`; `sweep_orphans`; `forget_mentions` |
| 7 days | the routine check, and catching up before it |

If Discord gives all active threads in one request, that is enough for events and every hour. The whole list, archived
threads included, is then read once a day and before a deletion is confirmed.

A channel that disappears from the list without being deleted owes a check and catching up when it is back: no events came
meanwhile, and Discord reports no gap for it.

**Cursors:** events never move them. Catching up reads again what events have stored, which costs little beside the check.

**Stop:** receive nothing more, finish the write in progress, turn what still waits into the two sets of section 4 and write
them, for a few seconds* at most. Renew `listed_at` once more, so that a gap begins at the stop, and after a crash at most an
hour* early. After a crash the next start owes every check.

**The admins' list changes only with a start, and no event outlives one:** only the IDs in those two sets do, and Discord is
asked for these messages anew. The judge relies on both ([leaving](leaving.md), section 7).

## 8. Limits

- New messages that were dropped arrive with catching up. A deletion that nobody told the archive about (a gap, or more
  than the sets hold) takes until the check has passed it. So does an edit.
- If the bot loses a channel and gets it back between two lists, nothing notices. The routine check finds what was deleted,
  within 7 days.
- An edit that changes no edit time isn't seen.
- A thread's name can show its first message's old words after that message was edited, until it is renamed.

## 9. What the test server has to answer

The new questions are in its [checklist](../owner/test-server.md#5-what-the-session-checks-first). The design depends on
these: does an edit's event hold the whole message; how long do answers lag behind events; what arrives when the bot loses
a channel and gets it back; can all active threads be had in one request; does the edit time move only when a message's
words are edited, not with link previews, pins or flags.

## 10. How it is built and tested

**First the test, against the store alone.** A small model knows, for every message, what the archive has been told, and so
what **may** be shown and what **must** be. Random steps with fixed seeds: written, edited, deleted, malformed; pages and
single answers that are written late or are stale; opt-out, opt-in, erasure, a restore, a channel taken off the list, a
deletion on request, markers that expire.

- **After every commit:** nothing is shown that the model forbids.
- **At the end, without any check:** after the events, and after asking for what was noted, everything is there whose newest
  version was let in. Only then the channels are read: that would repair a lost event, like a check, and hide the mistake.
- **At the end:** no refusal is left without a reason, a name that may be shown is, and placeholders stand where they must
  ([leaving](leaving.md), section 6). Hidden for ever is a mistake, too.
- **One fixed scenario per rule** as well, each broken on purpose once: seeds don't say which rule they cover.

Every later part has to pass the same test, with its own steps added:

1. The store (migration 0012): refusals and their margin, names, the list in the write, messages deleted on request;
   `save_edit` and `early_edits` go.
2. The writer: a full queue, a database that is gone, a stop at any point.
3. The reader's order, the pause and the jobs: a flood of malformed events, with a limit on requests.
4. Start and stop:
   - a start while Discord is out;
   - a run over several days, and then a channel is taken off the list: the gap begins at the stop, or after a crash at the
     last hourly list;
   - after that the channel is put back, and a backup is restored that lacks the messages of those days: the check brings back
     all that were posted before the gap;
   - the list changes only with a start, and no event outlives one.

## 11. The writer

Approved 1 Jan 2027, the owner's veto open. In `capture/waiting.py` (what waits) and `capture/writer.py` (what writes).

**Before anything else,** on every new connection, it removes again what is there of people who left. If that fails, it
writes nothing but that every channel owes a check. Then it takes one event after the other, and finishes each before the
next. It asks Discord nothing. To the reader it leaves only "something was noted", "read the channel list", "catch up" and
"this channel is said to be deleted". A crash may forget all four, because every start reads the list and owes every check.

**What waits** is bounded as in section 4. A deletion of many messages counts as many, and no text waits longer than an
hour\*. That hour also passes while the machine sleeps. Early markers may end only while nothing older waits; an event in
hand counts as waiting. The writer looks at the hour also while a write is going on.

**When a write fails,** it is one of three things:

| Error | It is | Then |
| --- | --- | --- |
| No connection, connection lost, outcome of a commit unknown, server stopping, disk full, too many connections, read-only, no permission, missing table | the database | the event stays in hand and everything waits. Writing one twice does no harm |
| A lock that isn't free, a deadlock | bad luck | three tries\*, then as a bad event |
| A value the database refuses; any error in our own code | this event | its number is noted, the reader asks, and the next event follows |

Such a list is never complete. So if the number can't be noted either, it is the database. And if 5 events\* fail in a row,
it isn't the events: **the writer stands still** and tries the last one again, at most a minute\* apart. `status` shows that
from its first moment. It ends when that event can be written, or when it has waited for an hour: then the rule for texts
applies as always, and the writer goes on. After that it doesn't stand still again until a message was stored (a deletion or
an ignored message doesn't count), or a lasting mistake in our own code would hold up every hour's events for another one.

**When a write hangs,** nothing comes back, not even an error. Connecting may take 5 seconds\*, a dead connection is noticed
after about 30\*, and the server ends every write after 5 minutes. None of that helps with a server that is there but
frozen. So the writer cuts its own connection when the text in hand has waited for an hour, and 5 seconds\* after a stop was
asked for. Then the write has failed like any other.

**Silence** of more than 5 minutes owes every check twice: when it is noticed, and when it ends. A check that came to its
end in between can't know of what was lost after it.

**A deletion is never given up.** If it can't be written, it is tried again every minute\* while other events go on. Nothing is
lost by that: whatever version is stored meanwhile goes with it. One that nobody understood stays as in section 2: hidden at
once, and Discord is asked, because removing is final.

**Nothing is noted for somebody who left.** The store looks at the author in the same write, which the event names or the
store knows. If their new message can't be written, its channel owes a check, because a placeholder could be missing. When
somebody leaves, the writer is told and forgets their ID, their key and the numbers of their changed messages within a
minute. If another program did it, such as the operator's command, their ID and key go within the hour. Their name after a
return is stored with their next message, or in the second case with the next one after that hour.

**Nothing of an event is said:** no content and no message number is in a log or an error, only the kind of error and the channel.
The process makes no memory dumps.

**`status` gets from it:** how many events wait and for how long the oldest has, how many texts and numbers were dropped,
whether the writer stands still or the database is gone and since when, since when events fail and how many (also after a
standstill, until a message is stored again), and how many deletions are still to be written.
