-- 0012_live_capture: what the store needs before events arrive while pages are read (docs/design/live-capture.md), and
-- what leaving the archive means (docs/design/leaving.md): everything of the member goes, and "Someone wrote something
-- here" stands where they wrote.

-- 1. A refused message is asked for by itself, once per event, instead of checking its whole channel.
ALTER TABLE refused_messages
    ADD COLUMN cause text NOT NULL DEFAULT 'not_understood' CHECK (cause IN
        ('not_understood',      -- an event or a message in an unknown shape
         'dropped',             -- too much was waiting, so the text was let go
         'not_written')),       -- the database refused it, or would remove it again
    ADD COLUMN asked_at timestamptz NULL;       -- Discord has answered since, or needn't be asked; NULL: ask
-- What was refused before was read, not told by an event: a check looks at it again.
UPDATE refused_messages SET asked_at = refused_at;
CREATE INDEX refused_messages_to_ask_idx ON refused_messages (channel_id, refused_at) WHERE asked_at IS NULL;

-- 2. Messages deleted here on request while they are still on Discord. Neither a restore nor a later backfill may
-- bring them back. In the rights schema, whose newest copy wins. The day only.
-- IF NOT EXISTS, here and below: a newer rights backup already has it.
CREATE TABLE IF NOT EXISTS rights.deleted_messages (
    message_id      bigint      PRIMARY KEY CHECK (message_id > 0),
    reason          text        NOT NULL CHECK (reason IN ('member_request', 'moderator')),
    deleted_on      date        NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')::date
);

CREATE OR REPLACE FUNCTION refuse_removed_message() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM redactions WHERE message_id = NEW.message_id)
       OR EXISTS (SELECT 1 FROM early_deletions WHERE message_id = NEW.message_id)
       OR EXISTS (SELECT 1 FROM rights.deleted_messages WHERE message_id = NEW.message_id)
       OR EXISTS (SELECT 1 FROM channels c
                  WHERE c.channel_id = NEW.channel_id AND (c.deleted_at IS NOT NULL
                     OR (c.kind = 'thread' AND EXISTS (
                         SELECT 1 FROM channels p
                         WHERE p.channel_id = c.parent_id AND p.deleted_at IS NOT NULL)))) THEN
        RAISE EXCEPTION 'message % was removed and is not stored again', NEW.message_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

-- 3. Everybody who left, for good or not, by keyed hash. One table instead of erasures, opt_outs and opt_out_periods.
CREATE TABLE IF NOT EXISTS rights.leavers (
    author_hash     bytea       PRIMARY KEY CHECK (length(author_hash) = 32),
    for_good        boolean     NOT NULL,       -- they asked to be erased: no way back
    returned_at     timestamptz NULL,           -- what they wrote after this is archived; NULL: still out
    mentions_gone   boolean     NULL DEFAULT false,  -- others' stored words name them no more; NULL: being done
    CHECK (NOT (for_good AND returned_at IS NOT NULL))
);
DO $$
BEGIN
    IF to_regclass('rights.erasures') IS NOT NULL THEN
        INSERT INTO rights.leavers (author_hash, for_good)
            SELECT author_hash, true FROM rights.erasures ON CONFLICT DO NOTHING;
        INSERT INTO rights.leavers (author_hash, for_good)
            SELECT author_hash, false FROM rights.opt_outs ON CONFLICT DO NOTHING;
        INSERT INTO rights.leavers (author_hash, for_good, returned_at)
            SELECT author_hash, false, max(opted_in_at) FROM rights.opt_out_periods GROUP BY author_hash
            ON CONFLICT DO NOTHING;
    END IF;
END;
$$;
DROP TABLE IF EXISTS rights.erasures, rights.opt_outs, rights.opt_out_periods;

-- 4. Where somebody who left wrote: after which entry, and nothing else. An entry is a stored message or a redaction
-- record; 0 is the channel's beginning. Several in a row are one, so the row doesn't say how many or whether it was one
-- person. No ID, time or number of theirs.
CREATE TABLE someone_wrote (
    channel_id      bigint      NOT NULL REFERENCES channels ON DELETE CASCADE,
    after_id        bigint      NOT NULL CHECK (after_id >= 0),
    PRIMARY KEY (channel_id, after_id)
);
CREATE INDEX redactions_channel_id_idx ON redactions (channel_id, message_id);

CREATE FUNCTION entry_before(p_channel_id bigint, p_id bigint) RETURNS bigint LANGUAGE sql STABLE AS $$
    SELECT greatest(0,
        (SELECT max(message_id) FROM messages WHERE channel_id = p_channel_id AND message_id < p_id),
        (SELECT max(message_id) FROM redactions WHERE channel_id = p_channel_id AND message_id < p_id))
$$;
CREATE FUNCTION entry_after(p_channel_id bigint, p_id bigint) RETURNS bigint LANGUAGE sql STABLE AS $$
    SELECT least(
        (SELECT min(message_id) FROM messages WHERE channel_id = p_channel_id AND message_id > p_id),
        (SELECT min(message_id) FROM redactions WHERE channel_id = p_channel_id AND message_id > p_id))
$$;

-- Whoever changes placeholders, or removes what they hang on, holds this lock: otherwise one could be hung on an entry
-- that is just going. Taken after the member's, the messages' and the refusals', before cursors and checks.
CREATE FUNCTION lock_places() RETURNS void LANGUAGE sql AS $$
    SELECT pg_advisory_xact_lock(485097476, 0);
$$;

-- These messages are of people who left, so nothing may keep their IDs: not as what a reply answers, and not as the
-- place where reading goes on. That moves to an entry nearby, and a little is read twice.
CREATE FUNCTION forget_ids(p_ids bigint[]) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    UPDATE messages SET reply_to_id = NULL WHERE reply_to_id = ANY(p_ids);
    UPDATE capture_cursors SET oldest_message_id = entry_after(channel_id, oldest_message_id)
        WHERE oldest_message_id = ANY(p_ids);
    UPDATE capture_cursors SET newest_message_id = nullif(entry_before(channel_id, newest_message_id), 0)
        WHERE newest_message_id = ANY(p_ids);
    UPDATE capture_checks SET before_id = entry_after(channel_id, before_id) WHERE before_id = ANY(p_ids);
END;
$$;
CREATE INDEX messages_reply_idx ON messages (reply_to_id) WHERE reply_to_id IS NOT NULL;

-- Before lock_places(), by whoever calls forget_ids() after it: message rows are locked before the places everywhere,
-- or two writes could wait for each other.
CREATE FUNCTION lock_replies(p_ids bigint[]) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM messages WHERE reply_to_id = ANY(p_ids) ORDER BY message_id FOR UPDATE;
END;
$$;

-- 5. Remove everything of a member, or what they wrote up to p_until. The caller holds the member's lock and has them
-- on the list. p_written: the kinds of messages that people write; what Discord wrote about them leaves no placeholder.
-- Returns the files to delete.
CREATE FUNCTION today_utc() RETURNS timestamptz LANGUAGE sql STABLE AS $$
    SELECT date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
$$;
CREATE FUNCTION remove_member(p_author_id bigint, p_written text[], p_until timestamptz DEFAULT NULL)
RETURNS SETOF text
LANGUAGE plpgsql AS $$
DECLARE
    ids bigint[];
    places bigint[];
    said boolean[];
BEGIN
    -- Theirs and the replies to them, in one order.
    PERFORM 1 FROM messages WHERE message_id IN (
            SELECT message_id FROM messages
                WHERE author_id = p_author_id AND (p_until IS NULL OR created_at <= p_until)
            UNION SELECT r.message_id FROM messages r JOIN messages m ON m.message_id = r.reply_to_id
                WHERE m.author_id = p_author_id AND (p_until IS NULL OR m.created_at <= p_until))
        ORDER BY message_id FOR UPDATE;
    SELECT coalesce(array_agg(message_id ORDER BY message_id), '{}'),
           coalesce(array_agg(channel_id ORDER BY message_id), '{}'),
           coalesce(array_agg(kind = ANY(p_written) ORDER BY message_id), '{}')
        INTO ids, places, said
        FROM messages WHERE author_id = p_author_id AND (p_until IS NULL OR created_at <= p_until);
    INSERT INTO blob_garbage (blob_path)
        SELECT blob_path FROM attachments WHERE message_id = ANY(ids) AND blob_path IS NOT NULL
        ON CONFLICT DO NOTHING;
    RETURN QUERY SELECT blob_path FROM attachments WHERE message_id = ANY(ids) AND blob_path IS NOT NULL;
    DELETE FROM refused_messages WHERE message_id = ANY(ids);
    PERFORM lock_places();
    DELETE FROM messages WHERE message_id = ANY(ids);
    -- A placeholder that hung on one of them hangs on the entry before it now, and becomes one with theirs.
    INSERT INTO someone_wrote
        SELECT DISTINCT g.channel_id, entry_before(g.channel_id, g.message_id)
        FROM unnest(ids, places, said) AS g(message_id, channel_id, said)
        WHERE g.said OR EXISTS (SELECT 1 FROM someone_wrote w
                                WHERE w.channel_id = g.channel_id AND w.after_id = g.message_id)
        ON CONFLICT DO NOTHING;
    DELETE FROM someone_wrote w USING unnest(ids, places) AS g(message_id, channel_id)
        WHERE w.channel_id = g.channel_id AND w.after_id = g.message_id;
    PERFORM forget_ids(ids);
    -- The names of threads they started are their words. (The thread's ID holds the time it was started.)
    UPDATE channels SET sealed_name = NULL, name_key_id = NULL, owner_id = NULL
        WHERE owner_id = p_author_id AND (p_until IS NULL
            OR to_timestamp(((channel_id >> 22) + 1420070400000) / 1000.0) <= p_until);
    DELETE FROM author_profiles WHERE author_id = p_author_id AND (p_until IS NULL OR captured_at <= p_until);
    -- Their key. If they are back, one from before is here only after a restore of an older keystore: it would open old
    -- backups again. What they wrote since is under a newer one, so a key in use stays. (Times alone don't tell: the
    -- return is timed by Discord's clock, a key by this one.)
    -- The ID goes by hand: after a restore there can be a key whose row in authors is missing. Of its two times only
    -- the day it was destroyed is left: when it was made is about when they first wrote.
    UPDATE keystore.author_keys k
        SET wrapped_key = NULL, author_id = NULL, created_at = today_utc(), destroyed_at = today_utc()
        WHERE k.author_id = p_author_id AND (p_until IS NULL OR (k.created_at <= p_until
            AND NOT EXISTS (SELECT 1 FROM messages m JOIN message_revisions r USING (message_id)
                            WHERE m.author_id = p_author_id AND r.key_id = k.key_id)
            AND NOT EXISTS (SELECT 1 FROM messages m JOIN attachments a USING (message_id)
                            WHERE m.author_id = p_author_id AND a.key_id = k.key_id)
            AND NOT EXISTS (SELECT 1 FROM author_profiles p
                            WHERE p.author_id = p_author_id AND p.key_id = k.key_id)
            AND NOT EXISTS (SELECT 1 FROM channels c
                            WHERE c.owner_id = p_author_id AND c.name_key_id = k.key_id)));
    IF p_until IS NULL THEN
        DELETE FROM authors WHERE author_id = p_author_id;
    END IF;
END;
$$;
DROP FUNCTION erase_author(bigint, bytea);
UPDATE keystore.author_keys
    SET created_at = date_trunc('day', destroyed_at AT TIME ZONE 'UTC') AT TIME ZONE 'UTC',
        destroyed_at = date_trunc('day', destroyed_at AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
    WHERE destroyed_at IS NOT NULL;
-- How many keys were ever destroyed tells every other process to forget the ones it holds in memory.
CREATE INDEX author_keys_destroyed_idx ON keystore.author_keys (destroyed_at) WHERE destroyed_at IS NOT NULL;

-- 6. A thread started from a message has the message's ID, and often its words as a name. So it has a name only while
-- that message is stored. A thread without one can't be told from a thread whose first message the archive never had,
-- so it has none either. A post's title in a forum is a text of its own. Replaces counting how often a name was hidden.
CREATE FUNCTION may_have_name(p_thread_id bigint, p_parent_id bigint) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS (SELECT 1 FROM channels p WHERE p.channel_id = p_parent_id AND p.kind = 'forum')
        OR EXISTS (SELECT 1 FROM messages m WHERE m.message_id = p_thread_id)
$$;
DROP TRIGGER channels_note_hidden_name ON channels;
DROP TRIGGER channels_remember_hidden_name ON channels;
DROP FUNCTION note_hidden_name();
DROP FUNCTION remember_hidden_name();
UPDATE channels c SET sealed_name = NULL, name_key_id = NULL
    WHERE c.sealed_name IS NOT NULL AND (c.name_hidden OR NOT may_have_name(c.channel_id, c.parent_id));
ALTER TABLE channels DROP COLUMN name_hidden, DROP COLUMN name_hidings;
DROP TABLE IF EXISTS rights.hidden_names;

-- By trigger, so that no way of removing a message can forget it.
CREATE FUNCTION drop_thread_name() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE channels c SET sealed_name = NULL, name_key_id = NULL
        WHERE c.channel_id = OLD.message_id AND c.sealed_name IS NOT NULL
        AND NOT may_have_name(c.channel_id, c.parent_id);
    RETURN NULL;
END;
$$;
CREATE TRIGGER messages_drop_thread_name AFTER DELETE ON messages
    FOR EACH ROW EXECUTE FUNCTION drop_thread_name();

-- 7. No stored words of a member who is out are left that could be edited, so nothing is marked any more. Old marks
-- become refusals: hidden until Discord was asked. An edit is stored like a message now, so none waits for its message.
DO $$
BEGIN
    IF to_regclass('rights.withheld') IS NOT NULL THEN
        INSERT INTO refused_messages (message_id, channel_id, cause)
            SELECT message_id, channel_id, 'not_written' FROM rights.withheld JOIN messages USING (message_id)
            ON CONFLICT DO NOTHING;
    END IF;
END;
$$;
CREATE OR REPLACE FUNCTION is_outdated(p_message_id bigint) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT EXISTS (SELECT 1 FROM refused_messages r WHERE r.message_id = p_message_id)
$$;
COMMENT ON FUNCTION is_outdated(bigint) IS
    'Must stay STABLE: it then sees the same snapshot as the query that calls it. As VOLATILE it would take a'
    ' newer one, and a refusal that went meanwhile would let the old words through. NULL counts as not outdated:'
    ' after an outer join, coalesce it.';
COMMENT ON FUNCTION is_hidden(bigint) IS 'Must stay STABLE, for the reason given at is_outdated.';
COMMENT ON FUNCTION is_unchecked(bigint) IS 'Must stay STABLE, for the reason given at is_outdated.';
DROP FUNCTION is_withheld(bigint);
DROP TABLE IF EXISTS rights.withheld;
DROP TABLE restores;
DROP TABLE early_edits;
