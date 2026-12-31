# Design: the live engine

Status: **approved 31 Dec 2026** by the coordinating session, the owner's veto open. Numbers marked * are
assumptions.

**Promise.** A message deleted on Discord leaves the archive: within seconds while capture runs, and after a
stop once the check below has passed it. Members' real messages are read
only when that check exists and is tested. Made-up text on the test server may come earlier: once the points
"before any real data" in the [plan](../PLAN.md) are merged and the discord.py adapter exists.

## 1. The check after a stop

**It covers everything stored, not a period.** A member can delete a three-year-old message during a one-hour
stop, and Discord keeps no list of deletions we could ask for. So the length of the stop doesn't matter;
only comparing the whole stored history finds them all.

**Malformed messages: two rules side by side.**

| | Reading what is new (backfill, catching up) | The check |
| --- | --- | --- |
| Asks | what does the message say? | is the message still there? |
| Needs | the content | the ID |
| More than two on a page, or in a row | stops in front of them, and the cursor doesn't pass. Discord's format has rather changed | goes on, because the IDs are enough to find deletions |
| Each of them | nothing stored | a stored one isn't shown until it was read properly; one that isn't stored is remembered by its ID |

The check moves no cursor, so it never helps the reading past them. And with more than two it doesn't end as *finished*
but as *not understood*, with their number in the report. The check itself is done then: every deletion was found, and
what nobody understands is hidden. So it isn't owed again for the same messages.

**Off the admin's list** a channel is checked, too: it loses what was deleted and gets newer versions of what is
stored, but no message the archive lacks. So it is read from just above its newest stored message, and stretches with
nothing stored in them are skipped.

**Where it ends:** below the last stored message, once the check has come as far down as the archive ever read. What was
never read isn't missing; the backfill brings it. So a finished channel costs no empty pages at its end.

**Names** are stored right after the list of channels was read, before the first message is compared. If a message turns
out to be withheld, its thread's name is hidden, and a newer name stored after that would count as a rename and be shown.
It may be the very words. That goes for channels off the list, too. If the store refuses a thread's name, the thread and
its channel aren't compared in that pass, and stay owed. After a restore, a thread that isn't in the list keeps its name hidden.

**An outage:** if a channel fails through all tries, Discord is asked for the server once. If that gets no answer
either, the pass ends, and the other channels stay owed.

**When.** A check is *owed*, per channel, after every start, after every `Gap`, and when an event for it
couldn't be stored. "Owed since" is written to the store first, so a crash can't lose it. Beside that, a
*routine* check runs every 7 days (a setting) in case an event was lost unnoticed; it follows no known gap,
so nothing waits for it.

**Before anything is read,** the engine checks that the bot has the message content intent, and refuses to
read without it: Discord would send every message with empty text, no embeds and no files.

**How.** Per channel and thread, newest first, one page (100 messages) at a time:

1. read the stored IDs and edit times below the position, **then** ask Discord for that page, so a message
   stored meanwhile is never taken for a missing one;
2. a stored ID that isn't in the page is only a **suspicion**, wherever it is. Ask Discord for that one
   message. It was deleted only if the answer is "unknown message" **and**, asked right after, the channel
   and its history can still be read, **and** it says "unknown message" once more after that yes: the permission
   could have been missing for the first answer only. Then redact it;
3. if the message comes back, keep it, and log that a page had a hole. Any other answer (no permission, an
   outage) changes nothing, and the check stays owed;
4. a newer edit time replaces the text and removes files the edit removed, and a message we don't have is
   stored. A message with neither text, files nor embeds, new or edited, counts only if the intent was
   there before and after it was read. Then the member really emptied it, and the old words go. For one that
   comes as an event, ask for the intent and read the message again;
   **A message in a shape nobody understands is there**: its ID counts as present, and it is never taken for
   deleted. Many of them don't stop a check, as they stop the backfill. If it is stored, its text isn't shown until
   it was read properly (`note_refused`), also after this check is done;
5. write the position. The next page begins right below it, and every stored ID in between is accounted for, so
   pages needn't overlap (with pages of one message an overlap would never get further).

If many messages turn out to be deleted, nothing pauses: each was confirmed on its own. The log warns loudly,
with the counts.

A gap in the middle of a check doesn't restart it, or old messages would never be reached. It finishes, and
one more full check follows.

**A member's own request works at once, in every case.** "Stop archiving me" and "erase me" act on the archive
directly; they wait at most for a write of that member already in progress. (A book already published keeps
what it has until its next edition.) Only a message deleted **on Discord while capture was stopped** has to
wait for the check. The operator's guide says it in this order, so nobody reads the table as the time for
their own request.

**How long such a deletion can take to arrive,** at one request a second*:

| Messages stored | One check |
| --- | --- |
| 10,000 | about 2 minutes |
| 100,000 | about 17 minutes |
| 1,000,000 | about 3 hours |

Each channel and thread adds at least one page, however few messages it has: 1,000 threads, about 17 minutes. Each
deleted message adds three requests: after a purge of 10,000 messages, about 8 hours more. They leave the archive one by one
during that time, not at the end.

After a stop: the rest of the stop, plus one check. If another gap falls into that check: two, and up to an hour*
between them. While Discord or the permission is missing, until it is back; `status` shows how long each channel has
been owed a check.

**Books** (Phase 5). A channel that is owed a check isn't printed until it is done, so no book holds a message
deleted during a stop. This is per channel: an unreadable one is left out, and the book says so; the others
don't wait for it. A routine check holds nothing up.

## 2. Events, and their order with the backfill

In detail, and changed in places: [live capture](live-capture.md).

Events are subscribed to **before** anything is read, and handled one at a time in the order they arrive. The
reader (catching up, checking, backfilling) works beside them on its own database connection.

| Situation | What makes it safe |
| --- | --- |
| Deletion or edit before the page with its message is stored | early markers in the store (built) |
| The same message from an event and a page | stored once; the later edit time wins (built) |
| Event for a message past the retention, or of an excluded member | the store refuses it (built) |
| **New message while catching up isn't finished** | stored, but `newest` doesn't move: it means "everything up to here was read". Live events move it only once the channel has caught up since the last gap |
| Unknown channel | drop the event, list the channels again (once a minute* at most), select again; a newly selected channel is backfilled |
| **An event nobody understands**, or one the database refuses | `Checks.unclear`: the messages it names aren't shown, and their channel owes a check; every channel, if nothing says which. If the store doesn't know the channel, it says so: list the channels again. The same for the rest of a bulk deletion with an unusable ID; its other messages are deleted at once |
| Channel or thread deleted | confirmed (gone from its history **and** from a fresh channel list), then marked |
| `Gap`, or more than 10,000* events waiting | every channel owes catching up and a check |

Files are fetched by a separate worker after their message is stored, so a large one holds nothing up.

## 3. One reader, in order of importance

Requests go out one at a time. After every page the reader picks the most important work left: catch up,
then **check, then** backfill. An old channel's first backfill can therefore never delay a deletion.
A rate limit pauses the reader for as long as Discord says; events go on.

## 4. What is retried, and for how long

| What fails | Tries |
| --- | --- |
| Writing down a deletion (message or channel) | until it is written, in a **list of its own that blocks nothing**: other deletions, events and reading go on. The wait doubles up to 5 minutes*. An error that can't go away by itself (a permission, wrong keys) is reported at once. `status` is unhealthy after 10 minutes* |
| Storing a new message or edit | 8 (about 2 minutes), then the channel owes a check, which brings it back |
| A request to Discord | 8, then the channel waits 15 minutes* and stays owed |
| Rate limit | as often as Discord says; not a failure |
| Lost database connection | a new one, with the same waits |
| Lost Discord connection | the library reconnects; if events were lost, `Gap` |

**A file that can't be fetched** gets a state (migration 0004), with a reason from a fixed list, never an
error's text:

| State | Meaning | Next try |
| --- | --- | --- |
| `waiting` | not fetched yet, or a temporary failure, or the wrong size | after 1 hour, 1 day, 7 days, 30 days*, then `given up` |
| `gone` | Discord says it was deleted | never |
| `given up` | four tries failed | only when the operator asks |
| `too large` | over the size cap | when the cap is raised |

An opted-out member's files aren't asked for and don't count as tries; opting in again resumes them.

**What is never read later.** Messages written during an opt-out stay unread, also after opting in again: the
member decided not to be recorded then. An edit made then counts too, and it hides the
older words that are stored: the live engine passes on *that* an opted-out member edited a message, and keeps
nothing of what. What was posted while a channel was off
the admin's list (in Discord's time, from the last run that saw it listed to the first that sees it listed
again) is read only when the operator asks for it. An *edit* made in that time still reaches a message that is
already stored: taking a channel off is the operator's choice about capturing, not a member's wish to be left
out, and the newer text is the one members want shown. The operator's guide says
what that means: members may have written there because it wasn't archived.

## 5. What the operator sees

`icearchive status` (IDs, plain channel names and numbers; never thread names, members or text):

- connected since when; events waiting; last event;
- per channel: backfill done or how far, last finished check, **owed since**, or **unreadable since**;
- deletions not written yet; files waiting, gone and given up;
- last run of each regular job: queue sweep and interrupted channel deletions hourly*, early markers
  hourly*, orphan sweep and retention daily*.

It exits with an error, for the container's health check, when a deletion has waited 10 minutes*, the
connection has been gone for 10 minutes*, or a channel that can be read has been owed a check for 24 hours*.
An unreadable channel is a warning, not an error, once it has been so for 24 hours*: its permission may never
come back, and the container must not stay unhealthy for it. Logs carry the same facts.

**Stopping** (`SIGTERM`): take no more events, finish the write in progress, close. The next start always owes
a check, however short the stop.

## 6. How it is tested, and in what order it is built

1. **Store**: file states (migration 0004); checks owed and their position, stored edit times in a range
   (migration 0009, `icearchive.store.checks`).
2. **The check**, on the fixture source: deletions and edits of new, old, first and last messages during a
   stop; pages with holes, and every other incomplete answer, remove nothing; permission lost between the page
   and the question; no intent, so no text or file is lost; a stop at every step; a gap inside a check.
3. **Events**, with backfill and check running at the same time: every awkward case of the fixture, in random
   order with a fixed seed, must end equal to the server.
4. **`status`, the schedule and the operator's guide**, with the table above.

Only then the discord.py adapter runs, on the test server. What must be confirmed there first is listed in
[the test server's checklist](../owner/test-server.md#5-what-the-session-checks-first).

## Decided

- **No brake on mass deletions** (coordinating session): each is confirmed on its own; a loud warning with the
  counts instead. If Discord ever answered wrongly for a message, removing it can't be undone.
- **A routine check every 7 days**, as a setting, to be revisited once the test server shows whether events are
  ever lost without a gap (coordinating session).
- **Every deletion is confirmed by asking for that message** (coordinating session): a gap in a page is strong
  evidence, but removal is final and one request is cheap.
