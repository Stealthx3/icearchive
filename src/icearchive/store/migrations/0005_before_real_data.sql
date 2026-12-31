-- 0005_before_real_data: what must be right before anything real is read.
--
-- * That a channel is off the list, and since when, is kept in the rights schema as well: an old archive
--   backup says the channel is still listed, and the newest rights backup must win.
-- * A gap the operator wants read after all is only marked. It goes when a run has really read it.

CREATE TABLE rights.off_list (
    channel_id      bigint      PRIMARY KEY,    -- no foreign key: it outlives an archive restore
    since           timestamptz NOT NULL        -- Discord's time when a run last saw it listed
);

INSERT INTO rights.off_list (channel_id, since)
    SELECT channel_id, listed_at FROM channels
    WHERE NOT archived AND listed_at IS NOT NULL AND deleted_at IS NULL;

ALTER TABLE rights.capture_gaps ADD COLUMN asked_at timestamptz NULL;

-- Whether a thread is private, so that taking its own ID off the list can be noticed while the bot can't
-- see it. NULL: not known, which counts as private. A thread listed only through its channel is public.
ALTER TABLE channels ADD COLUMN private boolean NULL;
UPDATE channels SET private = false WHERE kind = 'thread' AND archived AND NOT listed_itself;
