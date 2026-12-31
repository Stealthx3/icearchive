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

-- A stored message whose newer version was refused (0008) isn't shown: its text is out of date, and perhaps
-- what the member wanted gone. Unlike a mark in rights.withheld this ends as soon as the message was read
-- properly. Whatever shows content asks this function, in the same query; the rule about marks alone stays
-- in is_withheld.
CREATE OR REPLACE FUNCTION is_hidden(p_message_id bigint) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT is_withheld(p_message_id)
        OR EXISTS (SELECT 1 FROM refused_messages r WHERE r.message_id = p_message_id)
$$;
COMMENT ON FUNCTION is_hidden(bigint) IS 'Must stay STABLE, for the reason given at is_withheld.';

-- What was refused before this migration.
INSERT INTO capture_checks (channel_id, owed_since)
SELECT DISTINCT m.channel_id, now() FROM refused_messages r JOIN messages m USING (message_id)
ON CONFLICT DO NOTHING;
