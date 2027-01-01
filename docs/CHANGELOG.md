# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- The store is ready for live events (migration 0012): a message that an event named but nobody understood is asked for
  by itself instead of checking its channel; Discord's answers may lag; thread names go by the count of hidings; a
  message can be deleted here for good while it stays on Discord (`Archive.delete_on_request`).
- An archived message that its member edits while opted out loses its old words and files for good, instead of only
  hiding them. A thread started from a message loses its name with that, and when the message is deleted or its member
  erased (migration 0012).
- `icearchive member stop`, `start` and `erase`: the operator does what a member asked for. The member's ID is asked for
  and never part of the command line.
- The check after a stop (`icearchive.capture.check`): everything stored is compared with Discord, and what was deleted
  there is removed. Each message is asked for on its own before it counts as deleted.
- `[backups] archive_days`: how long archive backups are kept. The marks of withheld messages end three days after the
  last backup that could bring them back (migration 0010). An unknown section in the settings is an error now.
- A hidden thread name stays hidden after a restore of a backup that is older than that (migration 0011).
- After a restore every channel is hidden until it was compared with Discord (`Checks.restored`).
- A stored message whose newer version nobody understands isn't shown until it was read properly, and its channel
  owes a check. The report names it (`messages_outdated`).
- The store part for checks (`icearchive.store.checks`, migration 0009): which channels are owed a comparison with
  Discord after a gap, and how far each has come.
- Messages that can't be stored are remembered, and every report names them until they are (migration 0008).
- The name of a thread started from a withheld message stays hidden until the thread is renamed (migration 0007).
- Discord's messages, channels, events and refusals turned into the archive's records
  (`icearchive.capture.discord_data`), without a connection.
- Withheld words (migration 0006): a stored message that its member edits while opted out appears nowhere any
  more.
- Before any real data (migration 0005): nothing is read without the message content intent, a file counts as
  gone only by its message, taking a channel off counts even when Discord is out or an old backup is
  restored, and gaps can be read after all. If the intent is lost during a run, the run ends before it stores
  anything empty; a message its member really emptied is emptied in the archive too. The operator's guide
  begins.
- The backfill, more robust (migration 0004): one run at a time, a report in every case, one bad message or
  file holds nothing up, states for files that can't be fetched, and nothing read from an opt-out or from
  the time a channel was off the list.
- The backfill (`icearchive.capture.backfill`): resumable per channel, waits out rate limits, checks the
  history permission before believing an empty page, and finds channels deleted while it was stopped.
- The store, ready for the engine (migration 0003): sealed thread names, safe handling of a commit whose
  outcome is unknown, newer versions of stored messages, time limits, expiry of early markers, batch
  retention, channel deletion, files attached later, cursors and stored-ID ranges.
- Capture's source interface (`icearchive.capture.source`), channel selection from the settings file
  (`icearchive.capture.channels`), and a synthetic fixture source for the engine's tests.
- Capture store (`icearchive.store.archive`): opt-out and erasure checks under a per-member lock,
  per-author keys, sealed messages, edits, deletions, profiles and attachments; early deletions and
  edits; queued file clean-up and an orphan sweep; mentions as keyed pseudonyms; a `rights` schema with
  pepper and KEK check values (`icearchive rights init`); members'-rights defaults in `[capture]`;
  migration 0002; a Discord-neutral data model (`icearchive.model`); the sealed blob store.
- Phase 1 IceTome spike (`spikes/icetome/spike.py`, report in `docs/spikes/icetome.md`): upload, replace,
  access control and clean-up proven against the lab's Grimmory 3.6.0.
- `.icesuite.json` pinning devkit 1.2.0, with the icesuite-lab plug-in.

- Phase 0 foundations: plan, decision log, vendored standards, AGPL-3.0 licence.
- Python project with uv, Ruff, mypy and pytest; CI workflow for GitHub.
- Raw store schema (migration 0001): messages with revisions, attachments, content-free redaction records,
  per-author keys, erasures, rights requests, retention and capture cursors; a checksummed migration runner.
- Per-author envelope encryption (AES-256-GCM, wrapped data keys, keyed hashes of member IDs).
- Settings file with secrets by reference only; `icearchive config check`, `db migrate`, `db status`, `check`.
- Dockerfile and Compose file for the bot and PostgreSQL 17.
- Owner checklists (Discord application, test server, developer duties) and a draft privacy policy.
