-- 0006_withheld: stored messages whose member replaced the words while the archive could not keep the
-- new ones. The old words are not theirs any more and appear nowhere.
--
-- Only the message's ID: no time, no count, nothing of the new words. In the rights schema, so that a
-- restored archive backup can't bring the old words back.

-- IF NOT EXISTS: beside an archive backup from before this migration, the newest rights backup already has
-- the table, and its marks must stay.
CREATE TABLE IF NOT EXISTS rights.withheld (
    message_id      bigint      PRIMARY KEY CHECK (message_id > 0)
);

-- The one place that decides. Ask it in the same query that reads the content. The rule is a ruling that the
-- owner may still change; then a later migration replaces this function.
CREATE OR REPLACE FUNCTION is_withheld(p_message_id bigint) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT EXISTS (SELECT 1 FROM rights.withheld w WHERE w.message_id = p_message_id)
$$;
