-- 0010_marks_and_restores: what a restored archive backup brings back isn't shown before each channel was
-- compared with Discord (docs/design/marks-and-restores.md).
--
-- A backup can hold messages deleted since, and words replaced since. For words whose mark or refusal is
-- younger than the backup, nothing else would tell.

ALTER TABLE capture_checks
    ADD COLUMN restored_at timestamptz NULL;    -- hidden since then, until a check is finished

-- When the archive was restored: times only. A restore can bring back a message that was removed, so a mark
-- outlives the latest one, too, by the backups' lifetime (Archive.expire_marks).
CREATE TABLE restores (
    restored_at     timestamptz PRIMARY KEY
);

CREATE FUNCTION is_unchecked(p_channel_id bigint) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT EXISTS (SELECT 1 FROM capture_checks k
                   WHERE k.channel_id = p_channel_id AND k.restored_at IS NOT NULL)
$$;
COMMENT ON FUNCTION is_unchecked(bigint) IS 'Must stay STABLE, for the reason given at is_withheld.';

-- What is_hidden was until now: this message's own words are out of date. Its files aren't fetched.
CREATE FUNCTION is_outdated(p_message_id bigint) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT is_withheld(p_message_id)
        OR EXISTS (SELECT 1 FROM refused_messages r WHERE r.message_id = p_message_id)
$$;
COMMENT ON FUNCTION is_outdated(bigint) IS 'Must stay STABLE, for the reason given at is_withheld.';

-- Whatever shows content asks this one, in the same query.
CREATE OR REPLACE FUNCTION is_hidden(p_message_id bigint) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT is_outdated(p_message_id)
        OR EXISTS (SELECT 1 FROM messages m
                   WHERE m.message_id = p_message_id AND is_unchecked(m.channel_id))
$$;
