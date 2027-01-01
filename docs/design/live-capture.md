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
| a thread's name | how often it was hidden (section 5) | **new** |

**The one exception** the review found: a page with old words is on its way, the member opts out, edits, and opts in again
before the page is written. Nothing would know of the edit. So when an edit is refused for its member's wish, and the
message isn't stored but was written outside every opt-out, **its ID is noted** (`kept_out_edits`, for 24 hours, in no
backup): the page then stores it hidden. Never for an erased member.

## 2. Every event

| Event | What happens |
| --- | --- |
| **New message** | `save_message`. The store itself refuses one that isn't stored yet if its channel isn't on the list, in the same write, beside the rule for gaps |
| **Edit** | also `save_message`: it is judged by when the message was written, so list, gap, opt-out and retention count. `save_edit` and `early_edits` know none of that, and go. This needs an event that **holds the whole message**. Until the test server confirms it, or when one doesn't, only the ID is noted, and the reader asks |
| **Deletion** | a stored message is removed, on or off the list. Otherwise an early marker (the ID, 24 hours). Markers, and notes of the exception above, expire between two pages and only while no older event waits, so none ends while something older is on its way. An event that has waited longer than an hour* (the longest pause) doesn't hold them back for ever: it counts as a stop, and what waits is turned into the two sets of section 4 |
| **Blank message**, without proof that the content could be seen | `save_message`, then as one nobody understands. Even during an opt-out it removes nothing, because nobody can tell whether the words were replaced |
| **Channel or thread deleted** | the reader confirms it as today. If it can't, it tries again with the next list |
| **Channel, thread or permission changed**, or an unknown channel | the content is dropped, and the list is read again. A channel is **saved first, then read**, so nothing dropped is missed. IDs seen and not chosen are remembered until the next list, so a private thread doesn't cause a new one with every message |
| **`Gap`** | every channel owes a check. Every channel on the list is caught up first, empty ones too |

**An event nobody understands, or one the store can't write:**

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
IDs of deleted messages, and IDs of edited ones (with their member, so that nothing is noted for an erased one). They are
written before any later event: **deletions, then hidden IDs, then a `Gap`**, which brings back new messages. The sets are
bounded, too, at 1,000,000 IDs*. Beyond that they are dropped, the `Gap` stays, and `status` says so loudly.

The connection to Discord is never held up.

## 5. Thread names

A thread's name often has the words of the message it was started from, whoever started it. The count of hidings that
exists (`name_hidings`) decides; no clock does.

1. **As long as that message is redacted** (section 6), no name of the thread is shown or stored; it gets a neutral title.
   The same **for good** once the message was deleted, on Discord or here, or its member erased. Not after a removal by
   retention, and not for posts in forums. The thread's own messages stay.
   The count goes up when a redaction begins **and when it ends**, and with a deletion or erasure. So no further edit has
   to be counted, and no time is kept.
2. The reader notes every thread's count before it asks for the list, and hands it over with the name. If the count is
   higher by then, the name is ignored.
3. A hidden thread without a stored name takes the name and stays hidden. A hidden one with **another** name stored shows
   the new one.
4. A thread that is new to the store while its message is redacted or after it was deleted, or that `rights.hidden_names`
   knows, begins hidden and without a name.

So one reading after the redaction is never enough to call it a rename. `restored()` works this way already.

## 6. A member's wish while an event waits

| Between arrival and write | Result |
| --- | --- |
| opt-out | not stored, also if it was written before. If it was an edit of a stored message, the old words are removed (below) |
| opt-out and opt-in again | stored if neither writing nor edit time lies in between; else as above |
| erasure | not stored, and nothing is noted |
| taken off the list | nothing new is stored; edits and deletions of stored messages still count |

**Edited while out: the old words are redacted** (the owner's decision): text, link previews and files go for good, the
message stays as "[text removed: edited by the member]", and its ID in `rights` keeps any restore or backfill from bringing
them back. Because that can't be undone, only a version that was understood counts, and only if Discord's edit time is later
**and** its words or files really differ. That is compared in the same write, link previews left out, and nothing is stored
about it. So previews, pins and flags remove nothing, whatever Discord does with the time; a malformed event only hides.
Coming back restores nothing; an edit after that brings the new text.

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
| day* | `apply_retention`; `sweep_orphans`; `expire_marks` with `[backups] archive_days` |
| 7 days | the routine check, and catching up before it |

If Discord gives all active threads in one request, that is enough for events and every hour. The whole list, archived
threads included, is then read once a day and before a deletion is confirmed.

A channel that disappears from the list without being deleted owes a check and catching up when it is back: no events came
meanwhile, and Discord reports no gap for it.

**Cursors:** events never move them. Catching up reads again what events have stored, which costs little beside the check.

**Stop:** receive nothing more, finish the write in progress, turn what still waits into the two sets of section 4 and write
them, for a few seconds* at most. After a crash the next start owes every check.

## 8. Limits

- New messages that were dropped arrive with catching up. A deletion that nobody told the archive about (a gap, or more
  than the sets hold) takes until the check has passed it. So does an edit.
- If the bot loses a channel and gets it back between two lists, nothing notices. The routine check finds what was deleted,
  within 7 days.
- An edit that changes no edit time isn't seen.
- **A thread's name can still show old words** in two cases, both accepted: its message was redacted, and edited again after
  its member's return, before the thread was first saved; or somebody renames it to the old words after that.
- A thread renamed once, before the first list after that edit, stays without a name until its next rename.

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
- **At the end:** no refusal is left without a reason, and a name is shown after two readings that differ. Hidden for ever
  is a mistake, too.
- **One fixed scenario per rule** as well, each broken on purpose once: seeds don't say which rule they cover.

Every later part has to pass the same test, with its own steps added:

1. The store (migration 0012): refusals and their margin, names, the list in the write, messages deleted on request;
   `save_edit` and `early_edits` go.
2. The writer: a full queue, a database that is gone, a stop at any point.
3. The reader's order, the pause and the jobs: a flood of malformed events, with a limit on requests.
4. Start and stop: a start while Discord is out.
