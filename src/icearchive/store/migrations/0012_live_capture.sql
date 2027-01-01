-- 0012_live_capture: what the store needs before events arrive while pages are read
-- (docs/design/live-capture.md, sections 1 to 3, 5 and 6).

-- 1. A refused message is asked for by itself, once per event, instead of checking its whole channel.
ALTER TABLE refused_messages
    ADD COLUMN cause text NOT NULL DEFAULT 'not_understood' CHECK (cause IN
        ('not_understood',      -- an event or a message in an unknown shape
         'dropped',             -- too much was waiting, so the text was let go
         'not_written',         -- the database refused it, or would remove it again
         'wish')),              -- an older version was stored after an edit that its member's opt-out kept out
    ADD COLUMN asked_at timestamptz NULL;       -- Discord has answered since, or needn't be asked; NULL: ask
-- What was refused before was read, not told by an event: a check looks at it again.
UPDATE refused_messages SET asked_at = refused_at;
CREATE INDEX refused_messages_to_ask_idx ON refused_messages (channel_id, refused_at) WHERE asked_at IS NULL;

-- An edit that its member's opt-out keeps out, of a message that isn't stored: an older version may still be on its way.
-- If one is stored, it becomes a refusal like the others. A table of its own, because these notes are left out of the
-- archive's backup (docs/RAW-STORE.md): they concern somebody who wants nothing kept. Forgotten after 24 hours.
CREATE TABLE kept_out_edits (
    message_id      bigint      PRIMARY KEY CHECK (message_id > 0),
    noted_at        timestamptz NOT NULL DEFAULT now()
);
CREATE OR REPLACE FUNCTION forget_refused_message() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM refused_messages WHERE message_id = NEW.message_id;
    DELETE FROM kept_out_edits WHERE message_id = NEW.message_id;
    RETURN NULL;
END;
$$;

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

-- 3. A member who is out changes the words or files of a stored message: the old ones go for good (the owner's decision), with the link
-- previews and files, because nobody can say what of them the edit took away. The message's row stays, and its number
-- in rights.withheld says why it has no words: "[text removed: edited by the member]". Returns the files to delete.
CREATE FUNCTION redact_words(p_message_id bigint)
RETURNS SETOF text
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO blob_garbage (blob_path)
        SELECT blob_path FROM attachments WHERE message_id = p_message_id AND blob_path IS NOT NULL
        ON CONFLICT DO NOTHING;
    RETURN QUERY DELETE FROM attachments WHERE message_id = p_message_id AND blob_path IS NOT NULL
        RETURNING blob_path;
    DELETE FROM attachments WHERE message_id = p_message_id;
    DELETE FROM message_revisions WHERE message_id = p_message_id;
END;
$$;
SELECT count(*) FROM (SELECT redact_words(w.message_id) FROM rights.withheld w JOIN messages USING (message_id)) AS gone;

-- 4. Whether a thread may have a name at all. Started from a message, it often has that message's words as one. Not
-- while they are redacted, and never again once the message was deleted or its member erased. A removal by retention
-- is nobody's wish, and a post's title in a forum is a text of its own. Ask it in the same query as the name; it must
-- stay STABLE, for the reason given at is_withheld.
CREATE FUNCTION is_nameless(p_thread_id bigint, p_parent_id bigint) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT (is_withheld(p_thread_id)
            OR EXISTS (SELECT 1 FROM redactions r WHERE r.message_id = p_thread_id AND r.reason <> 'retention')
            OR EXISTS (SELECT 1 FROM early_deletions e WHERE e.message_id = p_thread_id)
            OR EXISTS (SELECT 1 FROM rights.deleted_messages d WHERE d.message_id = p_thread_id))
        AND NOT EXISTS (SELECT 1 FROM channels p WHERE p.channel_id = p_parent_id AND p.kind = 'forum')
$$;

-- 5. Every hiding of a thread's name counts, also of one that is hidden already, and takes the stored name along:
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

-- Threads of messages that were removed before this migration.
UPDATE channels c SET name_hidden = true, name_hidings = c.name_hidings + 1
    WHERE c.kind = 'thread' AND c.sealed_name IS NOT NULL AND is_nameless(c.channel_id, c.parent_id);

-- 6. An edit is stored like a message now, so none waits for its message. Those that did are read again by the check
-- that every start owes. erase_author is as in 0003, without early edits; and the threads started from the member's
-- messages lose their names, whoever gave them.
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
    PERFORM 1 FROM channels c JOIN messages m ON m.message_id = c.channel_id
        WHERE m.author_id = p_author_id ORDER BY c.channel_id FOR UPDATE OF c;
    UPDATE channels c SET name_hidden = true, name_hidings = c.name_hidings + 1
        FROM messages m WHERE m.message_id = c.channel_id AND m.author_id = p_author_id
        AND c.kind = 'thread' AND is_nameless(c.channel_id, c.parent_id);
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
