-- 0012_live_capture: what the store needs before events arrive while pages are read
-- (docs/design/live-capture.md, sections 1 to 3, 5 and 6).

-- 1. A refused message is asked for by itself, once per event, instead of checking its whole channel.
ALTER TABLE refused_messages
    ADD COLUMN cause text NOT NULL DEFAULT 'not_understood' CHECK (cause IN
        ('not_understood',      -- an event or a message in an unknown shape
         'dropped',             -- too much was waiting, so the text was let go
         'not_written',         -- the database refused it, or would remove it again
         'wish')),              -- an edit its member's opt-out keeps out, of a message that isn't stored: an older
                                -- version may still be on its way. Ends like an early marker
    ADD COLUMN asked_at timestamptz NULL;       -- Discord has answered since, or needn't be asked; NULL: ask
-- What was refused before was read, not told by an event: a check looks at it again.
UPDATE refused_messages SET asked_at = refused_at;
CREATE INDEX refused_messages_to_ask_idx ON refused_messages (channel_id, refused_at) WHERE asked_at IS NULL;

-- 2. Messages deleted here on request while they are still on Discord. Neither a restore nor a later backfill may
-- bring them back. In the rights schema, whose newest copy wins. The day only, as in rights.hidden_names.
-- IF NOT EXISTS: a newer rights backup already has it.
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

-- 3. Every hiding of a thread's name counts, also of one that is hidden already, and takes the stored name along:
-- it may be older than the hidden one, and then that would look like a rename and be shown. To hide a hidden name
-- again, raise name_hidings; the trigger sets it to the right count.
CREATE OR REPLACE FUNCTION note_hidden_name() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    counted integer := 0;
BEGIN
    IF NOT NEW.name_hidden THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF OLD.name_hidden AND NEW.name_hidings <= OLD.name_hidings THEN
            RETURN NEW;
        END IF;
        counted := OLD.name_hidings;
    END IF;
    NEW.name_hidings := 1 + greatest(counted,
        (SELECT h.hidings FROM rights.hidden_names h WHERE h.thread_id = NEW.channel_id));
    NEW.sealed_name := NULL;
    NEW.name_key_id := NULL;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION remember_hidden_name() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT NEW.name_hidden THEN
        RETURN NULL;
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF OLD.name_hidden AND NEW.name_hidings <= OLD.name_hidings THEN
            RETURN NULL;
        END IF;
    END IF;
    INSERT INTO rights.hidden_names AS h
        VALUES (NEW.channel_id, NEW.name_hidings, (now() AT TIME ZONE 'UTC')::date)
        ON CONFLICT (thread_id) DO UPDATE
        SET hidings = EXCLUDED.hidings, hidden_on = greatest(h.hidden_on, EXCLUDED.hidden_on);
    RETURN NULL;
END;
$$;

-- 4. An edit is stored like a message now, so none waits for its message. Those that did are read again by the check
-- that every start owes. (erase_author is as in 0003, without early edits.)
CREATE OR REPLACE FUNCTION erase_author(p_author_id bigint, p_author_hash bytea)
RETURNS SETOF text
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM messages WHERE author_id = p_author_id ORDER BY message_id FOR UPDATE;
    INSERT INTO blob_garbage (blob_path)
        SELECT a.blob_path FROM attachments a JOIN messages m USING (message_id)
        WHERE m.author_id = p_author_id AND a.blob_path IS NOT NULL
        ON CONFLICT DO NOTHING;
    RETURN QUERY
        SELECT a.blob_path FROM attachments a JOIN messages m USING (message_id)
        WHERE m.author_id = p_author_id AND a.blob_path IS NOT NULL;
    -- Only the day (UTC): one exact time would mark all these records as one person's.
    INSERT INTO redactions (message_id, channel_id, created_at, reason, redacted_at)
        SELECT message_id, channel_id, created_at, 'member_erasure',
               date_trunc('day', now(), 'UTC')
        FROM messages WHERE author_id = p_author_id ORDER BY message_id
        ON CONFLICT (message_id) DO NOTHING;
    DELETE FROM messages WHERE author_id = p_author_id;
    UPDATE channels SET sealed_name = NULL, name_key_id = NULL, owner_id = NULL
        WHERE owner_id = p_author_id;
    DELETE FROM author_profiles WHERE author_id = p_author_id;
    UPDATE keystore.author_keys
        SET wrapped_key = NULL, destroyed_at = now()
        WHERE author_id = p_author_id AND destroyed_at IS NULL;
    INSERT INTO rights.erasures (author_hash) VALUES (p_author_hash) ON CONFLICT DO NOTHING;
    DELETE FROM rights.opt_outs WHERE author_hash = p_author_hash;
    DELETE FROM authors WHERE author_id = p_author_id;
END;
$$;
DROP TABLE early_edits;
