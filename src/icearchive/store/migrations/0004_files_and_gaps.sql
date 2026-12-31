-- 0004_files_and_gaps: files that can't be fetched, and what is deliberately never read.
--
-- * Each file has a state, with a reason from a fixed list (never an error's text), so one that can't
--   be fetched is asked for less and less often, and one that was deleted never again.
-- * Messages written during an opt-out are never read later, also not after an opt-in: the periods are
--   kept by keyed hash, in the rights schema, whose newest copy wins on a restore.
-- * What was posted while a channel was off the admin's list is passed over when it is put back. A gap
--   is a stretch of **Discord's** time: from when a run last confirmed the channel as listed to when a
--   run first saw it listed again. It holds for the channel's threads too, except those listed by their
--   own ID. Gaps are kept in the rights schema: a restored archive backup must not undo them.

ALTER TABLE attachments
    ADD COLUMN fetch_state   text        NOT NULL DEFAULT 'waiting' CHECK (fetch_state IN
                                 ('waiting', 'stored', 'gone', 'given_up', 'too_large')),
    ADD COLUMN fetch_reason  text        NULL CHECK (fetch_reason IN
                                 ('deleted', 'unavailable', 'wrong_size', 'not_stored',
                                  'too_large')),
    ADD COLUMN fetch_tries   integer     NOT NULL DEFAULT 0 CHECK (fetch_tries >= 0),
    ADD COLUMN fetch_next_at timestamptz NULL,      -- not before this time; NULL: now
    ADD COLUMN fetch_cap     bigint      NULL;      -- the size cap it was refused under

UPDATE attachments SET fetch_state = 'stored' WHERE blob_path IS NOT NULL;

ALTER TABLE attachments ADD CONSTRAINT attachments_stored_means_file
    CHECK ((fetch_state = 'stored') = (blob_path IS NOT NULL));

CREATE INDEX attachments_unfetched_idx ON attachments (attachment_id) WHERE fetch_state <> 'stored';

CREATE TABLE rights.opt_out_periods (
    author_hash     bytea       NOT NULL CHECK (length(author_hash) = 32),
    opted_out_at    timestamptz NOT NULL,
    opted_in_at     timestamptz NOT NULL,
    PRIMARY KEY (author_hash, opted_out_at),
    CHECK (opted_in_at >= opted_out_at)
);

ALTER TABLE channels
    ADD COLUMN listed_at     timestamptz NULL,      -- Discord's time when a run last saw it listed
    ADD COLUMN listed_itself boolean     NOT NULL DEFAULT false;  -- a thread, by its own ID

CREATE TABLE rights.capture_gaps (
    channel_id      bigint      NOT NULL,       -- no foreign key: it outlives an archive restore
    started_at      timestamptz NOT NULL,
    ended_at        timestamptz NOT NULL,
    PRIMARY KEY (channel_id, started_at),
    CHECK (ended_at > started_at)
);
