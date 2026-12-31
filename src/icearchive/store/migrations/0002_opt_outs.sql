-- 0002_opt_outs: members who asked not to be archived from now on.
--
-- Like erasures, a member is recorded only by a keyed hash (HMAC with the secret pepper, computed by
-- the application), never by Discord ID. Capture checks both lists before it stores anything.
-- Opting out is forward-looking: removing what was already captured is the deletion and erasure
-- commands' job (Phase 3). Opting back in deletes the row.

CREATE TABLE opt_outs (
    author_hash     bytea       PRIMARY KEY CHECK (length(author_hash) = 32),
    opted_out_at    timestamptz NOT NULL DEFAULT now()
);
