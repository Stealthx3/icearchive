# Design: the live engine

Status: **proposal, 31 Dec 2026**, before any code. Numbers marked * are assumptions.

**Promise.** A message deleted on Discord leaves the archive: within seconds while capture runs, and after a
stop once the check below has passed it. No real data is read before that check exists and is tested.

## 1. The check after a stop

**It covers everything stored, not a period.** A member can delete a three-year-old message during a one-hour
stop, and Discord keeps no list of deletions we could ask for. So the length of the stop doesn't matter;
only comparing the whole stored history finds them all.

**When.** A check is *owed* after every start, after every `Gap`, when an event couldn't be stored, and every
7 days* in case an event was lost unnoticed. "Owed since" is written to the store first, so a crash can't
lose it.

**How.** Per channel and thread, newest first, one page (100 messages) at a time:

1. read the stored IDs and edit times below the position, **then** ask Discord for that page, so a message
   stored meanwhile is never taken for a missing one;
2. a stored ID that lies **between two messages of the same page** and isn't in it was deleted: redact it;
3. anything else is only a suspicion: newer than the newest returned, older than the oldest at the end of a
   channel, or an empty page. Ask for that one message by ID. Only "unknown message" counts as deleted; no
   permission, an outage or any other error changes nothing, and the check stays owed;
4. a newer edit time replaces the text, and a message we don't have is stored;
5. write the position. Consecutive pages overlap by one message, so step 2 has no holes between them.

A gap in the middle of a check doesn't restart it, or old messages would never be reached. It finishes, and
one more full check follows.

**How long a deletion can take to arrive** (for the operator's guide), at one request a second*:

| Messages stored | One check |
| --- | --- |
| 10,000 | about 2 minutes |
| 100,000 | about 17 minutes |
| 1,000,000 | about 3 hours |

After a stop: the rest of the stop, plus one check. If another gap falls into that check: two. If Discord
or the permission is missing, until it is back; `status` shows how long a check has been owed.

**Books.** No book is rendered while a check is owed (Phase 5), so a book never prints a message that was
deleted during a stop.

## 2. Events, and their order with the backfill

Events are subscribed to **before** anything is read, and handled one at a time in the order they arrive. The
reader (catching up, checking, backfilling) works beside them on its own database connection.

| Situation | What makes it safe |
| --- | --- |
| Deletion or edit before the page with its message is stored | early markers in the store (built) |
| The same message from an event and a page | stored once; the later edit time wins (built) |
| Event for a message past the retention, or of an excluded member | the store refuses it (built) |
| **New message while catching up isn't finished** | stored, but `newest` doesn't move: it means "everything up to here was read". Live events move it only once the channel has caught up since the last gap |
| Unknown channel | drop the event, list the channels again (once a minute* at most), select again; a newly selected channel is backfilled |
| Channel or thread deleted | marked by a task of its own, until written |
| `Gap`, or more than 10,000* events waiting | every channel owes catching up and a check |

Files are fetched by a separate worker after their message is stored, so a large one holds nothing up.

## 3. One reader, in order of importance

Requests go out one at a time. After every page the reader picks the most important work left: catch up,
then **check, then** backfill. An old channel's first backfill can therefore never delay a deletion.
A rate limit pauses the reader for as long as Discord says; events go on.

## 4. What is retried, and for how long

| What fails | Tries |
| --- | --- |
| Writing down a deletion (message or channel) | until it is written; a warning, and `status` unhealthy after 10 minutes* |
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

## 5. What the operator sees

`icearchive status` (IDs, plain channel names and numbers; never thread names, members or text):

- connected since when; events waiting; last event;
- per channel: backfill done or how far, unreadable or not, last finished check, and **owed since**;
- deletions not written yet; files waiting, gone and given up;
- last run of each regular job: queue sweep and interrupted channel deletions hourly*, early markers
  hourly*, orphan sweep and retention daily*.

It exits with an error, for the container's health check, when a deletion has waited 10 minutes*, the
connection has been gone for 10 minutes*, or a check has been owed for 24 hours*. Logs carry the same facts.

**Stopping** (`SIGTERM`): take no more events, finish the write in progress, close. The next start always owes
a check, however short the stop.

## 6. How it is tested, and in what order it is built

1. **Store** (migration 0004): file states, checks owed and their position, stored edit times in a range.
2. **The check**, on the fixture source: deletions and edits of new, old, first and last messages during a
   stop; every kind of incomplete answer removes nothing; a stop at every step; a gap inside a check.
3. **Events**, with backfill and check running at the same time: every awkward case of the fixture, in random
   order with a fixed seed, must end equal to the server.
4. **`status`, the schedule and the operator's guide**, with the table above.

Only then the discord.py adapter runs, on the test server. There it must be confirmed first that a page has
no holes, that asking for a deleted message gives "unknown message" (and a missing permission doesn't), and
what the real request rate is.

## Open

1. **A brake on mass deletions?** If a check finds that most of a channel is gone, should it wait for the
   operator? Recommended: no. Every deletion is certain on its own, and waiting would break the promise;
   warn loudly instead. The cost: if Discord ever answered wrongly, removal can't be undone.
2. **Is one more check a week enough** for events lost without a gap? It is a guess until the test server
   shows whether that happens at all.
