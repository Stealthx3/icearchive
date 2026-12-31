# Design: live capture

Status: **proposed 31 Dec 2026**, for review before anything is built. Details section 2 of the
[live engine's design](live-engine.md) and replaces it where they differ. Numbers marked * are assumptions.

**Promise.** Whatever order things arrive in, the archive ends up as if they had come in the right one. If that can't
be known, the words are hidden until Discord was asked.

## 1. Who does what

| | Does | Never |
| --- | --- | --- |
| **The writer** (own database connection) | writes events to the store | asks Discord anything; moves a cursor |
| **The reader** (the one that exists) | everything that asks Discord: single messages, channel list, catching up, checks, backfill; and the jobs, between two pages | writes from an event |
| **The file worker** (own connection) | fetches files of messages already stored | holds up the other two |

So the only place where the two meet is the store, and it decides, inside one write, with the message locked. **No
order between event, check and backfill is needed:**

| They disagree about | What decides | |
| --- | --- | --- |
| whether the message exists | the deletion, always. Its record, or an early marker, refuses every later version | built |
| whose wish counts | the opt-out or erasure in the store at the moment of the write, not of the event | built |
| the text | Discord's later edit time. An equal one changes nothing | built |
| whether a refused message can be shown again | the time read: only a reading that began after the refusal takes it back. An event never does | built |
| a thread's name | the time read (section 4) | **new** |

Because of that, an event that can't be written at once may be tried again after later ones.

## 2. Every event

| Event | What happens |
| --- | --- |
| **New message** | `save_message`. The store refuses one from a channel that isn't on the list, in the same write (**new**: today only the caller checks) |
| **Edit** | `save_message` too: the event holds the whole message. A message the archive lacks is stored in its edited form, if it may be stored at all: it is judged by when it was written, so an opt-out, a gap, the retention and the list count as for any other. `save_edit` and `early_edits` aren't used any more: they keep an edit without knowing any of that. They go in a later migration |
| **Deletion**, stored | removed, on or off the list |
| **Deletion**, not stored | an early marker (the ID, 24 hours), in any channel. Markers expire between two pages of the reader, so none ends while an older page is on its way |
| **Blank message**, without proof that the content could be seen | as one nobody understands |
| **Channel or thread deleted** | handed to the reader, which confirms it as today. If it can't, it tries again with the next channel list |
| **Channel, thread or permission changed**, or an event from an unknown channel | the event's content is dropped, and the reader reads the channel list again. A channel is **saved first, then read**, so what was dropped before is in its first page. The IDs that were seen and not chosen are remembered, so a private thread doesn't cause a new list with every message |
| **`Gap`** | every channel owes a check, and is caught up first |

**An event nobody understands, or one the database refuses:**

- *It names messages, and the store can place them:* they are hidden and noted (`refused_messages`). The reader then asks
  for **just those**, before any other work, with the question about the intent before and after. If one can be read, it
  is shown; if it is gone, that is confirmed as in the check; if it still can't be understood or stored, it stays
  hidden and is tried again by the next check.
- *It names nothing usable, or only part of a bulk deletion:* the channel owes a check; without a channel, every one.

**This changes a ruling:** until now a named message made its whole channel owe a check. After a format change, a busy
channel would be checked without end, and one request answers the same question. A crash in between loses nothing,
because every start owes all checks.

**If writing fails:** the event goes to a waiting list and later ones go on. A lost connection doesn't count as a try;
nothing is written until it is back. Otherwise, after 8 tries a message or edit is treated as refused by the database.
A deletion is tried until it is written.

**What waits in memory** is bounded: 10,000 events* or 64 MB* of text, the waiting list included. When it is full,
**all of it is dropped**, and a `Gap` takes its place, written before any later event. Then edits and deletions wait for
the check, and `status` says so. The connection to Discord is never held up.

## 3. A member's wish while an event waits

| Between arrival and write | Result |
| --- | --- |
| opt-out | not stored, also if it was written before. If it was an edit of a stored message, the old words are hidden |
| opt-out and opt-in again | stored if neither writing nor edit time lies in between; else as above |
| erasure | not stored, and nothing is noted |
| taken off the list | nothing new is stored; edits and deletions of stored messages still count |

The list comes from the settings file, so today it changes only with a restart. Private threads change sides while
running; the rule is the same.

## 4. When a thread's name was read

A thread's row gets `name_read_at` and `name_confirmed` (migration 0012). The time is the database's, taken before the
channel list is asked for; saving a thread without one isn't possible any more.

1. A reading that isn't later than `name_read_at` changes nothing about the name.
2. Every new mark on the message hides the name, sets `name_confirmed` to false, and `name_read_at` to the **end of that
   day (UTC)**. Not the exact time, which would say when a member edited. Until then no reading counts; the name is hidden
   anyway.
3. The next reading is stored, still hidden, and confirms. **Only a later reading with another name shows it.**
   A thread first stored while its message is marked begins hidden and unconfirmed, too.

So one reading after the mark is never enough to call it a rename. That also closes the two limits accepted in
[marks and restores](marks-and-restores.md#3-hidden-thread-names): a rename the archive hadn't noticed, and a thread that
comes back under the quoted words. The price: a thread renamed once, soon after the mark, stays without a name until its
next rename. `restored()` hides by the same rule. The order that the check keeps today (names first) stays, as a second
lock.

## 5. Start, work, stop

**Start,** in this order; events are received from step 1 and written from step 5:

1. connect, and wait until Discord says that events are coming;
2. `owe()` for every channel: once here and at a `Gap`, and no longer in `Check`;
3. finish interrupted deletions, and take channels off the list;
4. the intent, both clocks, the channel list; save channels and names;
5. write events; the reader begins.

If Discord or the database doesn't answer, the engine waits and tries again; it doesn't end. Without the intent nothing
is read. When it comes back, that is a `Gap`.

**The reader's next piece of work,** after every page: messages to read again, deleted channels, the channel list, jobs
that are due, catching up, checks, backfill. A check or list doesn't begin again before a pause **as long as its last
one took**, at least 10 minutes* for a channel's check and 1 minute* for the list. So a connection that keeps breaking
can't use up all requests. Only a start begins at once.

**Jobs.** When each last ran is stored, so a restart neither skips nor repeats them:

| Every | What |
| --- | --- |
| hour* | channel list (names, and `listed_at`, so a gap never reaches back further than that); `sweep`; `finish_deleted_channels`; `expire_early` |
| day* | `apply_retention`; `sweep_orphans`; `expire_marks` with `[backups] archive_days` |
| 7 days | the routine check, and catching up before it |

A channel that disappears from the list without being deleted owes a check and catching up when it is back: no events
came meanwhile, and Discord reports no gap for it.

**Cursors:** events never move them. Catching up reads again what events have stored already, which costs little beside
the check that comes with it. This replaces the rule in section 2 of the live engine's design.

**Stop:** receive nothing more, finish the write in progress, close. What still waits is dropped. A crash is the same,
since the next start owes every check.

## 6. Limits

- After a full queue or a gap, a deletion takes until the check has passed it, not seconds.
- If the bot loses a channel and gets it back between two readings of the list, nothing notices. The routine check finds
  what was deleted, within 7 days.
- An edit that changes no edit time isn't seen.

## 7. What the test server has to answer

Eight questions are new in its [checklist](../owner/test-server.md#5-what-the-session-checks-first). The design depends
on three:

- **Does an edit's event hold the whole message?** If not, the reader has to read every edited message again.
- **Asked right after an event, does Discord already answer with the new state?** If not, a reading that begins after a
  refusal could still bring the old words, and must wait.
- **What arrives when the bot loses the right to see a channel, and gets it back?** Perhaps nothing (section 6).

## 8. How it is built and tested

1. The store: names (migration 0012), the list in the write, `unclear` for single messages.
2. The writer, with its queue and waiting list. 3. The reader's order, the pause and the jobs. 4. Start and stop.

The main test: every awkward case of the made-up server, with events, checks and backfill at the same time, in random
order with fixed seeds, delays between arrival and write, and a stop at any point. It must end equal to the server, and
**at no moment show words that the store already knew to be replaced or deleted**.
