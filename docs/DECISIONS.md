# Decision & action log

Dated, append-only history of the owner's decisions and actions (Repo Structure Standard §6). Entries
marked `by claude` are choices the owner delegated (16 Dec: "No approval questions": reversible choices go
ahead on Claude's recommendation, with the owner's veto open). A reversal is a new entry.

- **2026-11-13** · decision · IceArchive is a planned project for archiving one specific Discord server; original software (brand ARC-001, ARC-004)
- **2026-11-27** · decision · 1.0 is all nine phases with all six templates (Glacier, Chat, Paperback, Yearbook, Transcript, Gallery)
- **2026-11-27** · decision · Python throughout: discord.py for the bot, EbookLib for the books, PostgreSQL for the raw store
- **2026-11-27** · decision · Docker containers on their own container host, uploading to IceTome over the network
- **2026-11-27** · decision · Backups by an outside service
- **2026-11-27** · decision · Public repository under AGPL-3.0
- **2026-11-27** · decision · The Discord application is owned by a developer team
- **2026-11-27** · decision · Books are tested only in IceTome's web reader
- **2026-11-27** · decision · Target server: under 100 members, two to five years of history
- **2026-11-27** · decision · Members' rights first: deletion command, content-free redaction records, per-author keys destroyed on deletion, retention jobs, a shutdown procedure — _why:_ Discord's Developer Terms require a privacy policy, deletion on request, limited retention and encryption at rest; the plan assumes members consented to an archive outside Discord
- **2026-11-27** · decision · A public announcement at least seven days before each yearly run
- **2026-11-27** · decision · The owner's web panel sits behind IceSuite sign-in; any member can download an available year
- **2026-11-27** · note · IceSignal's Discord module may replace IceArchive's own bot after 1.0
- **2026-12-16** · decision · Move Phase 0 early (from plan week 6) as an extra session, local only until the owner creates the GitHub repository — _why:_ spare weekly usage after the reset (master plan Chapter 6, levers)
- **2026-12-16** · decision · No approval questions: reversible choices go ahead on Claude's recommendation, logged here with the owner's veto open
- **2026-12-17** · action · Repository created locally with `main` as the default branch and the public identity set repo-locally (by claude)
- **2026-12-17** · decision · Adopt the Repo Structure (v1.1), PII Redaction (v1), VM Lab (v1.4) and Token Usage Optimization (v1.3) standards, vendored in `docs/standards/` (by claude)
- **2026-12-17** · decision · Dependency management with uv and a committed `uv.lock`; Ruff for lint and format; mypy strict; pytest (by claude) — _why:_ one fast tool for venvs and locking; reproducible container builds
- **2026-12-17** · decision · discord.py and EbookLib enter as optional extras (`bot`, `render`) in the phases that use them; Phase 0's runtime needs only psycopg and cryptography (by claude)
- **2026-12-17** · decision · Python 3.12 or newer; the container runs Python 3.13; PostgreSQL 17 (by claude) — _why:_ current stable lines with long support
- **2026-12-17** · decision · Migrations are plain SQL files applied in order by a small runner with checksums, not Alembic (by claude) — _why:_ the schema leans on PostgreSQL features (partial indexes, functions); no ORM is planned
- **2026-12-17** · decision · Envelope encryption: each author gets a data key (AES-256-GCM) wrapped by a key-encryption key that lives outside the database as a secret file; erasure destroys the wrapped key (by claude) — _why:_ per-author keys destroyed on deletion (27 Nov) also make old backups unreadable for that author
- **2026-12-17** · decision · Redaction records hold only message ID, channel, original timestamp, reason and when; never author or content. Erasure blocks re-capture with a keyed hash, not the user ID (by claude)
- **2026-12-17** · decision · Secrets by reference only: the settings file names secret files (Docker secrets); inline secret values and secret environment variables are refused (by claude)
- **2026-12-17** · decision · Unit tests that need no services run on the host in a repository-local virtual environment; PostgreSQL tests run in a lab guest (by claude, per the coordinating session's brief)
- **2026-12-17** · decision · Erasure reaches backups through a separate keystore: the wrapped keys move to their own `keystore` schema; archive backups leave it out (logical dumps, 35-day retention), and the keystore has its own backups with a 7-day retention. Erasure is complete for content once the oldest keystore backup has aged out (7 days) and for plaintext metadata once the oldest archive backup has (35 days). No physical backups or WAL archiving (by claude; both numbers are assumptions) — _why:_ a backup that also held the wrapped key could restore an erased author's content; the coordinating session's review found this
- **2026-12-17** · decision · Erasure deletes the author row and every message row by the author in the live database; `messages.author_id` is not pseudonymised. Phase 3 may move the ID mapping into the keystore to shorten the metadata delay (by claude)
- **2026-12-17** · note · Migration 0001 was edited in place (keystore schema, corrected comment). It had not been applied to any database yet; from now on the append-only rule holds (by claude)
- **2026-12-17** · approval · Passed the Phase 0 gate (foundations)
- **2026-12-17** · decision · Name the GitHub repository `icearchive` (lowercase, per the Repo Structure Standard) rather than `IceArchive`
- **2026-12-17** · action · Created the public GitHub repository `Stealthx3/icearchive`, empty, for the session to push `main` and open the first pull request
- **2026-12-26** · change · Run the Phase 1 IceTome spike against the lab's Grimmory (icesuite-lab's shared server guest, v3.6.0) through labkit, never the owner's live IceTome; questions only the live IceTome can answer go to the owner (coordinating session's instruction)
- **2026-12-26** · decision · Pin the devkit release 1.2.0 in `.icesuite.json` and list icesuite-lab 0.1.0 as a plug-in (shared rules of 24 Dec)
- **2026-12-26** · decision · Publishing design from the spike: the first edition of a year is uploaded, and every later edition replaces the file under the same book ID, each followed by a library rescan; a 409 on upload means the year is already there (by claude)
- **2026-12-26** · decision · The archive gets a library of its own on IceTome, assigned only to the server's members, and IceArchive signs in with its own Grimmory account limited to that library (by claude; the owner's questions in docs/spikes/icetome.md)
- **2026-12-31** · change · Start Phase 2 (capture core) ahead of the open Phase 1 gate, building what needs neither the owner's IceTome answers nor the Discord application against synthetic fixtures; the gate stays the owner's (coordinating session's call, after the owner's "Don't stop, keep pushing development forward unless I intervene")
- **2026-12-31** · decision · Members can opt out of being archived from now on: a keyed-hash list beside the erasure list, checked before anything is stored; opting out can be undone, erasure can't (by claude)
- **2026-12-31** · decision · A message with a redaction record is never stored again, so a backfill can't restore what a member deleted; an edit is accepted only from the message's own author (by claude)
- **2026-12-31** · decision · Attachment files are named by the SHA-256 of their ciphertext, two folder levels deep, written atomically with mode 600 (by claude)
- **2026-12-31** · decision · The opt-out and erasure check that counts runs at write time, under a per-member advisory lock (writes shared, opt-out and erasure exclusive), so an opt-out during a backfill page stores nothing more of that member; the store runs its connection in autocommit with one transaction block per write (by claude, after the coordinating session's review)
- **2026-12-31** · note · What an opt-out does to messages already stored, to others' replies and quotes, and to mentions is parked for the owner with recommendations (docs/RAW-STORE.md, "What an opt-out does")
- **2026-12-31** · decision · After the coordinating session's review of icearchive#4: deletions and edits that arrive before their message is stored are kept (a content-free marker; a sealed edit) and applied at write time; each message is locked by ID while stored or deleted, and a trigger refuses a removed message; files to delete are queued in the same transaction and swept until done, with an orphan sweep after an hour; keys are cached only after commit (by claude)
- **2026-12-31** · decision · Exclusion lists move to a `rights` schema with check values for the pepper and KEK; capture refuses to start without them or on a mismatch (`icearchive rights init`); the rights schema is backed up on its own, and a restore always uses its newest copy (coordinating session's review; by claude)
- **2026-12-31** · change · Members'-rights defaults until the owner decides, each one setting or function: keep only an edited message's latest text; an attachment removed by an edit is removed here; mentions stored as keyed pseudonyms; bots and webhooks not captured; attachments over 100 MB or of the wrong size keep metadata only (coordinating session's review, on the owner's standing "keep pushing" instruction; questions parked for the owner)
- **2026-12-31** · note · Migration 0002 was replaced in place (0002_capture_rights) before any database outside CI's scratch runs applied it
- **2026-12-31** · decision · Edited messages: only the latest text is archived, no earlier versions (owner: "Keep all five", relayed by the coordinating session)
- **2026-12-31** · decision · An attachment removed by an edit is removed from the archive too (owner)
- **2026-12-31** · decision · Mentions of members are stored as keyed pseudonyms that erasure breaks; words of an erased member that others quoted stay, as part of the other member's message (owner)
- **2026-12-31** · decision · Bot and webhook messages aren't captured (owner)
- **2026-12-31** · decision · The newest opt-out and erasure lists always win over a restored backup; capture never starts without them (owner)
- **2026-12-31** · decision · After the second review of icearchive#4: mentions become pseudonyms once, on entry, so an early edit never holds a member's ID; `rights init` refuses a store that holds data without its exclusion lists; a restore must erase listed members again before capture starts (Phase 3) (by claude)
- **2026-12-31** · decision · Capture reads from a `Source` interface (history pages, files, events, and errors that say whether to wait, retry or give up); only the future discord.py adapter knows Discord's library (by claude)
- **2026-12-31** · decision · A listed channel covers its public threads, later ones included; a private thread is captured only if its own ID is listed, because most of the channel can't see it; listing a category lists nothing in it (by claude)
- **2026-12-31** · change · Phase 3's gate now requires the restore command, built and tested: the draft privacy policy promises it (coordinating session)
