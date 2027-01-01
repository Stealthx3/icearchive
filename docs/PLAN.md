# IceArchive plan

IceArchive archives one Discord server's chat into a raw store and publishes it once a year into IceTome
as ebooks. The raw store is the master copy; everything readers see is rebuilt from it.

**Sources.** The IceSuite 2027 master plan (Chapter 3, *IceArchive*; Chapter 6, phase 5b and the week
table) and the decisions of 27 November 2026 in [DECISIONS.md](DECISIONS.md). The full 27 November plan
isn't in this repository; anything this file adds beyond the master plan is marked **[assumption]** and
stays open to the owner's veto.

**Shape.** Nine phases; 1.0 is all nine, with all six templates. Every phase ends at a **gate** that the
owner passes. A gate passed is logged in [DECISIONS.md](DECISIONS.md); the next phase doesn't start
before it.

| Phase | Name | Weeks (master plan) | Calendar |
| --- | --- | --- | --- |
| 0 | Foundations | 6 (moved early to week 4) | from 17 Dec 2026 |
| 1 | IceTome spike | 6–7 | needs the live IceTome |
| 2 | Capture core | 8 | 11–17 Jan |
| 3 | Member rights | 9 | 18–24 Jan |
| 4 | Renderer and six templates | 10 | 25–31 Jan |
| 5 | Publishing | 11 | 1–7 Feb |
| 6 | Web panel | 12 | 8–14 Feb |
| 7 | Download command | 12 | 8–14 Feb |
| 8 | Seven-day notice and launch | 13–14 | 15–28 Feb; 1.0 around 26 Feb |

## Phase 0: Foundations

**Goal.** A repository that every later phase builds on without rework: conventions, standards, the
Python project and its checks, the raw store's schema shaped for members' rights, configuration with
secrets by reference only, containers, and the owner's checklists.

### Definition of done

Phase 0 is done when all of these hold, and the owner has passed its gate:

- [x] Git repository on `main`, work on topic branches, public identity set repo-locally; AGPL-3.0 licence.
- [x] `docs/` per the Repo Structure Standard: README, PLAN, DECISIONS, CHANGELOG, USAGE-PLAN, LAB;
      the four standards vendored in `docs/standards/` and named in `CLAUDE.md`.
- [x] `.claude/settings.json` sets `"effortLevel": "medium"`.
- [x] Python project: `src/` layout, `pyproject.toml`, locked dependencies (`uv.lock`), Ruff lint and
      format, mypy strict, pytest.
- [x] CI workflow ready for GitHub (`.github/workflows/ci.yml`): lint, types, unit tests, PostgreSQL
      integration tests, PII scan, repo check. It runs once the repository exists on GitHub.
- [x] Raw store: PostgreSQL schema and migrations for guilds, channels, authors, per-author keys,
      messages with revisions (edits), attachments, content-free redaction records, retention and
      rights requests; a migration runner with checksums.
- [x] Envelope encryption module: per-author data keys wrapped by a key-encryption key; destroying a
      key leaves that author's content unreadable.
- [x] Configuration: a TOML file for settings, every secret as a file reference; inline secrets refused.
- [x] `Dockerfile` and `compose.yaml` for the bot plus PostgreSQL, secrets as Docker secrets.
- [x] Owner checklists: the Discord application under a developer team, the test server, the Discord
      Developer Terms duties, and a privacy policy marked **draft**.
- [x] PostgreSQL integration tests pass against PostgreSQL in a lab guest.
- [x] **Gate:** the owner reviewed Phase 0 and passed it (2026-12-17).

**Exit tests.** `ruff check`, `ruff format --check`, `mypy`, `pytest` all pass; `pytest -m pg` passes with
`ICEARCHIVE_TEST_DSN` pointing at a scratch PostgreSQL 17; `node scripts/repo-check.mjs check` reports
`COMPLIANT`; `node scripts/pii-scan.mjs scan` reports `CLEAN`.

## Phase 1: IceTome spike

**Goal.** Prove IceArchive can publish into IceTome before building on it (master plan, Chapter 3:
IceTome's upload path is IceArchive's dependency).

Run against the lab's Grimmory (icesuite-lab's shared server guest), never the live IceTome (coordinating
session, 26 Dec).

- [x] Pin the Grimmory version for the spike: v3.6.0, the lab's (the plan named API 3.5.0).
- [x] Upload an EPUB through Grimmory's upload endpoint.
- [x] Replace an uploaded book (the yearly re-run after a redaction): same book ID, new file.
- [x] Check whether a second user can see the archive: only users assigned to the library can.
- [x] IceTome's volume encryption: Grimmory has none, so it depends on IceTome's host. Only the live
      IceTome can answer that; the question is with the owner.
- [x] Record the answers in `docs/spikes/icetome.md`.
- [ ] **Gate:** the owner reads the spike report and answers its questions on the live IceTome.

**Exit test.** A scripted upload, replace and second-user check against the lab's Grimmory, written up
(passed 11/11 on 26 Dec). **Gate:** the owner reads the spike report.

## Phase 2: Capture core

**Goal.** The IceArchive bot captures the admin-listed channels of one server into the raw store.

Started ahead of the Phase 1 gate on the coordinating session's call (31 Dec): everything that needs neither
the owner's IceTome answers nor the Discord application is built against synthetic fixtures first. None of
the five IceTome answers affects Phase 2. The live parts need the Discord application and test server.

- [x] Capture exclusions: an opt-out list beside the erasure list, both by keyed hash, checked before
      anything is stored (migration 0002).
- [x] Store layer: per-author keys made on first sight; sealed messages, edits as revisions, deletions as
      content-free redactions, bulk deletes, sealed profile snapshots; removed messages never restored.
- [x] Attachments sealed with the author's key onto the blob volume (content-addressed, atomic writes).
- [x] A Discord-neutral capture model and source interface, with a synthetic fixture source that produces
      the awkward cases on demand (`tests/fixture_source.py`).
- [x] Admin channel list (settings file first, panel in Phase 6): a listed channel covers its public
      threads; a private thread needs its own listing. Selection is built; the engine doesn't use it yet.
- [x] The store, made ready for the engine (its own PR, before the backfill; reviews of 31 Dec):
  - [x] After an error at commit, files are left to the sweep: the commit may have succeeded, and
        deleting them would lose them for good.
  - [x] A message with a newer `edited_at` than the stored one replaces its text.
  - [x] Early markers and early edits expire.
  - [x] A lock timeout, and a transaction timeout well below the orphan sweep's hour.
  - [x] `sweep_orphans` refuses when no attachments are recorded but files exist.
  - [x] Cached keys are cleared in every `Archive` after an erasure.
  - [x] `redact_message` takes the message lock, for retention.
  - [x] `log_error_verbosity=terse` on the database.
  - [x] Thread names sealed like message content and erased with their owner's data; no name stored
        when the owner isn't known. Before any thread is stored.
  - [x] What the engine needs: attach a file later (when only its metadata was kept), redact a deleted
        channel (only on a certain deletion, never when it's merely unreadable), list the stored IDs
        in a range (to find missed deletions), cursor methods.
- [x] REST backfill with resumable cursors (`capture_cursors`), rate-limit backoff, restart without gaps.
      Only an empty page ends a channel; when the **first** page is empty, the history permission is
      checked before the channel is marked finished. Tested by stopping at every request and every
      store write.
- [x] Before the live engine, from the backfill's review (its own PR): one run at a time; unlist a channel the
      bot can't see; one bad file or message doesn't hold up its channel; file sizes and refused files; a
      count of missing files; a channel put back on the list is captured from that moment; a second busy
      server stopped at every step of the second run.

**What may be read when.** Made-up text on the test server: once everything "before any real data" below is merged
and the discord.py adapter exists. Members' real messages: only when every box under
[Before the first real message](#before-the-first-real-message) is ticked.

- [x] **Before any real data** (the review of the robust backfill; its own PR, before the store part for checks):
  - [x] A channel is taken off the list by its stored ID before Discord is asked. The operator's guide says
        a run is needed between taking a channel off and putting it back.
  - [x] `read_passed_over`: covers the threads, keeps the gap until it is really read, and works beside a
        running reader.
  - [x] An old archive restored beside the newest rights backup keeps the gaps and doesn't read them.
  - [x] Nothing is read without the message content intent. A file counts as gone only after its message, read
        again, no longer lists it.
  - [x] If the intent is lost during a run, nothing is stored empty, and no cursor or gap passes it.
- [x] Before any real data, too: **withheld text** (its own PR). A stored message that its member edits during an
      opt-out appears nowhere from then on. (Replaced in step 1 of live capture: everything of theirs goes.)
- [x] Before any member's real message (its own PR): the archive backups' lifetime is a setting (35 days). The marks that
      it ended are gone with step 1 of live capture.
- [ ] From the test server: how many pages are read twice because of a blank message (`pages_read_twice` in the
      report). Those that Discord writes itself, such as "joined the server", no longer count.
- [x] The store part for checks (migration 0009): which channel is owed a comparison with Discord, since when, and
      how far it has come.
- [x] After an archive backup is restored, every channel owes a check and is hidden until it is done
      (`Checks.restored`). The restore command calls it (Phase 3).
- [x] Before any member's real message, too: **a hidden thread name stays hidden**. (Since step 1 of live
      capture there is none: a name goes with its message.)
- [x] Before any member's real message, too: **a refused message is remembered.** Its ID is stored in the step that
      moves the cursor, and every report names it until the message is stored. Malformed messages in a row count
      across pages and channels. An entry without an ID in the list of channels doesn't end the run; no channel
      counts as deleted in that run.
- [x] A stored message whose newer version is malformed isn't shown, and leaves its channel owed a check; so does an
      event nobody understands (`Checks.unclear`).
- [ ] Later: read the cursor again after claiming the reader's lock on a new
      connection; a test that a stopped migration leaves nothing behind.
- [x] Discord's data turned into the archive's records (`icearchive.capture.discord_data`), from its public
      documentation and made-up examples; no connection, no token.
- [ ] Later, if the owner wants them: polls, with the same rules as any text (the question is its author's words);
      stickers and buttons. Until then the archive says only that one was there. They can still be read while they
      exist on Discord.

**Exit test.** In the owner's test server: backfill of a seeded channel, then live edits and deletes, show
up correctly; a restart mid-backfill resumes without duplicates. **Gate:** owner.

### Before the first real message

The one list. **Real** means written by a member, on the real server. The owner's gate can be read from it: while a box
is open, no real message is read. Whatever a later review adds goes here too.

**1. Built and tested, without a connection**

- [x] What the reviews of 31 Dec asked for: every point ticked above.
- [x] **The check after a stop**, on the fixture source ([design](design/live-engine.md)):
  - [x] The check counts the IDs of malformed messages as present. It reads the messages in `refused_messages` again,
        by ID if a page didn't have them, and hands what it refuses and what it understood to the store (`note_refused`
        with `read_at`).
  - [x] In a channel off the list, the check compares what is stored but stores no message the archive lacks.
  - [x] The check saves the thread from a current list before `finish()`. If the thread isn't in the list after a
        restore, its name goes: it may be an old one.
- [ ] **Live capture:** create, edit (latest text only), delete (redaction record), bulk delete.
  - [x] The [design](design/live-capture.md) is reviewed. Where it differs from the points below, it counts.
  - [x] The test against a model of what may be shown, first against the store alone (`tests/store_model.py`).
  - [x] Step 1, the store (migration 0012), with what leaving the archive means ([design](design/leaving.md)): everything of
    the member goes, and a placeholder stays.
  - [ ] The return of a member is timed by Discord's clock: `member start` asks for it once the adapter exists, and
    until then takes the database's.
  - [ ] An ID in `rights.deleted_messages` ends once Discord confirmed that the message is gone and no backup holds it. Until
    then it is kept for good, as the privacy draft says.
  - [ ] Early markers expire only while no older event waits, and an event that waited an hour counts as a stop.
  - [ ] From the test server: whether a thread without a first message can be told for certain. Then it may have its name.
  - [ ] Failed deletions are retried; deleted channels, and deletions missed while offline, are handled.
  - [ ] Edits and deletions of messages already read that happened while capture was stopped.
  - [ ] An event from an unknown channel: drop it, list the channels again, select again.
  - [ ] The queue sweep and the orphan sweep run on a schedule.
  - [ ] Clean up what migration 0012 left of the time before it, or start with a new, empty archive: replies to messages that
    were never stored, and deletion records with the reason `member_erasure`. Only made-up data has any so far.
  - [x] The writer, too, begins only after `remove_who_left` is through (`Reader.run` does it for everything that reads).
  - [ ] Logs and `status` name no message by its ID, only at DEBUG; the setting for the log's level says so. The restore
    command calls `Checks.restored()` also when only the keys were restored.
  - [ ] Step 3, the judge: in `places_at_the_end` a placeholder is excused only by a reason from when its message was stored,
    not by any further up; and `catch_up` in `tests/made_up_writer.py` ends once the channels were caught up.
  - [ ] Step 3, the model: channels that are deleted, and steps that hang. Later: channels that are moved, and clocks that jump.
  - [ ] Only one writer at a time: a lock in the database, held for as long as it runs. Before anything starts the writer.
  - [ ] Step 4, start and stop: "last seen listed" (`listed_at`) is renewed with the hourly list and at an orderly stop, so a
    gap doesn't cover days that were captured. Two tests: a run over several days with a channel taken off the list at the
    end, and then a restore from a backup that lacks the messages of those days. The check brings them back.
  - [ ] Step 4: the list changes only with a start, and no event outlives one. With a test: the judge relies on it
    ([leaving](design/leaving.md), section 7).
  - [ ] A check is owed at the program's start and at a gap, not at every pass: `owe()` moves out of `Check`.
  - [x] **Before live events:** a thread has a name only while the message it was started from is stored.
  - [ ] The engine calls `owe()` at its start before it goes on with a running check, and skips an unreadable channel
        in `due()`, which would otherwise stay first.
  - [x] The writer passes `NotUnderstood`, an incomplete bulk deletion and an event the database refused to
        `Checks.unclear`.
  - [ ] Step 3: the reader calls `expire_early` only while `Writer.markers_may_end()`, and `status` shows `Writer.state()`.
  - [ ] After a format change a busy channel must not be checked without end: an event nobody understands owes a check
        only if its refusal is new or it names something the store can't place.
  - [ ] With the live engine: `listed_at` refreshed regularly, or a gap after months of running would cover them all;
        an edit of a message in a gap isn't kept.
  - [ ] The engine's schedule runs `forget_mentions` daily.
- [ ] **`icearchive status`** and the container's health check, as in the design.
  - [ ] `status` says that a channel is hidden because of a restore.

**2. On the test server, with made-up text only**

This needs the owner's Discord application and test server. Everything "before any real data" is merged; the adapter is
what is missing.

- [ ] The discord.py adapter, with the least intents (Guilds, Guild Messages, Message Content)
      [assumption]. Runs only once the Discord application and test server exist. It checks the history
      permission itself: without it Discord returns an empty page, not an error (checked in Discord's
      documentation, 31 Dec).
- [ ] The adapter requests the message content intent when it connects. `may_see_content` reads only the switch in the
      Developer Portal; without the request, live events could come blank while the switch is on.
- [ ] Every question in the [test server's checklist](owner/test-server.md#5-what-the-session-checks-first) is
      answered, and what the answers change is built.
- [ ] The exit test of this phase has passed.

**3. The owner's part**

- [ ] Discord's Developer Terms and Developer Policy read, and the
      [questions only the owner can answer](owner/discord-developer-duties.md#questions-only-the-owner-can-answer)
      answered: above all whether members' messages may be published as books, and how members agreed.
- [ ] The backup service chosen, and `[backups] archive_days` set to match it
      ([why](OPERATOR-GUIDE.md#backups)).
- [ ] **Gate:** the owner allows the first real message.

**4. What the privacy policy promises** (coordinating session's ruling of 31 Dec; the owner's veto is open)

A promise nobody can use yet isn't kept, so these come before the first real message, too. They are taken out of
Phases 3 to 8, smallest first; their full lists stay there.

- [ ] **The operator's commands** for what the store can already do: a member stops being archived, and starts again;
      a message is deleted; a member is erased.
  - [x] `member stop`, `start` and `erase`.
  - [ ] `message delete`, for a member or a moderator. It says so if a thread was started from the message: that
        thread loses its name.
  - [x] A list in `rights` of messages deleted on request: the store refuses them for good, and a restore removes them
        again. First version: it keeps the IDs for good, and the privacy policy says so.
  - [ ] Later: an ID leaves that list once Discord has confirmed that the message is gone, and no backup holds it.
- [ ] **The backups and the restore command** (Phase 3): the three streams, and a restore that hides every channel until
      it is checked and removes again who left.
- [ ] **The members' commands** on Discord: "leave the archive", come back, delete a message, erase for good. The
      owner reads the texts first.
- [ ] **The privacy policy** (Phase 8) is read by the owner, final and published where members find it, and they were told beforehand that
      archiving starts.

## Phase 3: Member rights

**Goal.** Members' rights first: any member can remove their messages, and removal is real.

- [ ] A deletion command any member can use (one message, a range, or everything) [assumption on scope].
- [ ] Content-free redaction records in place of removed messages.
- [ ] Erasure: destroy the author's key (crypto-shredding), remove their messages, delete their profile
      and the author row, so `messages.author_id` no longer exists in the live database. Archive backups
      keep that plaintext ID (with times and channels, no content) until they age out (35 days).
- [ ] A restore procedure and command: always the newest `rights` backup; every member who left
      is removed again from the restored data before capture starts (an archive backup still holds
      their rows). Capture's exclusion check alone doesn't remove them. Capture refuses to start on a restored
      archive until the command has run; today `check_rights` accepts an old archive with the newest
      rights backup.
  - [ ] Its order: restore, migrate, `Checks.restored()`, and only then anything else.
  - [ ] An archive that is newer than the rights backup: a migration can count as applied while its table in `rights`
        is missing. The command says so before anything is stored, or makes the table.
  - [ ] It calls `Checks.restored()`: every channel owes a check. Until it is done, nothing of that channel is shown:
        books, search and exports included. Thread names too. The restored rows can hold deleted and replaced words.
  - [ ] An archive backup from before migration 0004 or 0005, beside a newer rights backup: their tables in
        `rights` exist already, and the migration must neither fail nor empty them (0006 is written that way).
- [ ] Backups in three streams (`docs/RAW-STORE.md`, *Backups*): the archive without the `keystore` and
      `rights` schemas (35-day retention), the keystore alone (7-day retention) and the rights schema
      alone (newest always kept); logical dumps only. Erasure
      is complete for content after 7 days and for metadata after 35 [assumption: both numbers].
- [ ] Erasure blocks re-capture (keyed hash of the author, no ID kept) [assumption].
- [ ] Retention jobs per channel; a log of each run.
- [ ] A shutdown procedure: destroy every key, drop the store, confirm.

**Exit test.** For a test member: delete one message, then erase everything; the store holds only
that message's record, placeholders and a destroyed key. Take both backups before the erasure, then let the keystore
backups age out (simulated): restoring the archive backup with the current keystore can't open that
author's content.
Then the **restore command**, on a real `pg_dump` and restore: take an archive backup, erase the member,
restore that backup with the newest rights backup. The member's rows and files are there; capture
**refuses to start**; the restore command runs; none of them remain, and capture starts.
**Gate:** owner. The restore command is part of the exit test, because the draft privacy policy promises it.

## Phase 4: Renderer and six templates

**Goal.** Yearly books from the raw store, with media and volumes, valid under EPUBCheck.

- [ ] What a message held and the archive doesn't keep is named in its place: "forwarded message", "poll".
      A note that a thread was started or renamed takes the name from `channel_name`; the message itself has none.
- [ ] "Someone wrote something here" where `Archive.places` says so; a thread without a name has a neutral title. A message
      that is hidden for now is shown like a removed one.
- [ ] Glacier first, then Chat, Paperback, Yearbook, Transcript and Gallery.
- [ ] Media inside the book; volumes when a year is too large [assumption: size threshold set here].
- [ ] Redaction records rendered as placeholders, never as content.
- [ ] EPUBCheck in CI; books checked only in IceTome's web reader (27 Nov).

**Exit test.** One year of the test server's archive renders in all six templates and passes EPUBCheck.
**Gate:** owner reads the Glacier book in IceTome's web reader.

## Phase 5: Publishing

**Goal.** The yearly run: announce, wait, render, upload.

- [ ] A public announcement in the server at least seven days before each yearly run.
- [ ] The run renders and uploads to IceTome (the Phase 1 paths), replacing earlier editions.
- [ ] Backups by an outside service (27 Nov): the two streams from Phase 3 with their retention set at
      the service [assumption: dumps are also encrypted before they leave].

**Exit test.** A dry-run yearly run against the test server and a test IceTome library. **Gate:** owner.

## Phase 6: Web panel

**Goal.** A web panel for the owner behind IceSuite sign-in (Keycloak, from icesuite-server).

- [ ] Channels to archive, templates, the run calendar, retention.
- [ ] Rights requests and their status (no content shown).
- [ ] Sign-in through IceSuite's Keycloak (OIDC) [assumption on the protocol].

**Exit test.** The owner signs in and changes the channel list; a non-owner is refused. **Gate:** owner.

## Phase 7: Download command

**Goal.** Any member can download an available year.

- [ ] A member's own export says which of their messages are hidden for now, and why.
- [ ] A command that gives a member a year's book (link or file) once that year is published.
- [ ] Rate-limited; logged without content.

**Exit test.** A test member downloads a published year; an unpublished year is refused. **Gate:** owner.

## Phase 8: Seven-day notice and launch

**Goal.** IceArchive 1.0 on the real server.

- [ ] Privacy policy final and published (owner).
- [ ] The seven-day notice in the real server (week 13).
- [ ] First yearly run for past years (week 14); 1.0 around 26 February.
- [ ] Release per the suite's release rules (owner: repository, tag, release).

**Exit test.** The past years' books are in IceTome and readable by members; deletion and download work in
the real server. **Gate:** owner (the 1.0 release).
