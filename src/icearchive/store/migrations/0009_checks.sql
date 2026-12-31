-- 0009_checks: which channels are owed a comparison with Discord, and how far it has come.
--
-- A message deleted on Discord while capture was stopped gives no event. Only comparing everything
-- stored finds it (docs/design/live-engine.md). "Owed" is written before anything else happens, so a
-- crash can't lose it, and it is kept per channel.

CREATE TABLE capture_checks (
    channel_id      bigint      PRIMARY KEY REFERENCES channels ON DELETE CASCADE,
    owed_since      timestamptz NULL,       -- a known gap; books and health look at this
    owed_again      timestamptz NULL,       -- another gap, after the running check had begun
    started_at      timestamptz NULL,       -- a check is running
    before_id       bigint      NULL,       -- it goes on below this ID; NULL: from the newest
    covered_until   timestamptz NULL,       -- when the last finished check began: it found every
                                            -- deletion made before that
    unreadable_since timestamptz NULL,
    CHECK (owed_again IS NULL OR (started_at IS NOT NULL AND owed_since IS NOT NULL)),
    CHECK (before_id IS NULL OR started_at IS NOT NULL)
);

-- For reading a channel's stored messages stretch by stretch, by ID. Without it every stretch would sort
-- the whole channel.
CREATE INDEX messages_channel_id_idx ON messages (channel_id, message_id);
