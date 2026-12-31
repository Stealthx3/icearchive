-- 0003_store_for_engine: what the store needs before the capture engine writes to it.
--
-- * A thread's name is its starter's words: sealed with their key, never in clear, and gone with
--   their data. Checks make the database refuse a thread name in clear.
-- * redact_message takes the message's lock itself, so retention and channel deletion can't race a
--   write of the same message. Both work in batches from the application (each message costs a lock,
--   and PostgreSQL's lock table is finite); an erasure works on whole sets under the member's lock.
-- * A deleted channel is marked, and refuses new messages.
--
-- Lock order, everywhere: member, then message, then rows. Rows of several messages are locked in
-- ascending ID order.

-- ---------- thread names ----------

ALTER TABLE channels
    ALTER COLUMN name DROP NOT NULL,
    ADD COLUMN owner_id     bigint      NULL REFERENCES authors ON DELETE SET NULL,
    ADD COLUMN sealed_name  bytea       NULL,   -- sealed with the owner's key (icearchive.crypto)
    ADD COLUMN name_key_id  uuid        NULL REFERENCES keystore.author_keys,
    ADD COLUMN deleted_at   timestamptz NULL;   -- certainly deleted on Discord

UPDATE channels SET name = NULL WHERE kind = 'thread';

ALTER TABLE channels
    ADD CONSTRAINT channels_thread_names_never_in_clear CHECK (
        CASE WHEN kind = 'thread' THEN name IS NULL
             ELSE name IS NOT NULL AND sealed_name IS NULL AND owner_id IS NULL END),
    ADD CONSTRAINT channels_sealed_name_has_key_and_owner CHECK (
        (sealed_name IS NULL AND name_key_id IS NULL)
        OR (sealed_name IS NOT NULL AND name_key_id IS NOT NULL AND owner_id IS NOT NULL)),
    -- version 1, nonce, tag: text in clear can't pass for a sealed value by accident
    ADD CONSTRAINT channels_sealed_name_looks_sealed CHECK (
        sealed_name IS NULL
        OR (octet_length(sealed_name) >= 29 AND get_byte(sealed_name, 0) = 1));

CREATE INDEX channels_owner_idx ON channels (owner_id) WHERE owner_id IS NOT NULL;
CREATE INDEX channels_parent_idx ON channels (parent_id) WHERE parent_id IS NOT NULL;

-- ---------- capture progress ----------

ALTER TABLE capture_cursors ADD COLUMN newest_message_id bigint NULL;

-- ---------- locks and removal ----------

-- One place computes a message's lock (class 0x1CEA0002); the application calls it too.
CREATE FUNCTION lock_message(p_message_id bigint) RETURNS void LANGUAGE sql AS $$
    SELECT pg_advisory_xact_lock(
        485097474, (p_message_id # (p_message_id >> 32))::bit(32)::integer);
$$;

CREATE OR REPLACE FUNCTION redact_message(p_message_id bigint, p_reason text)
RETURNS SETOF text
LANGUAGE plpgsql AS $$
DECLARE
    m messages%ROWTYPE;
BEGIN
    PERFORM lock_message(p_message_id);
    SELECT * INTO m FROM messages WHERE message_id = p_message_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN;
    END IF;
    INSERT INTO blob_garbage (blob_path)
        SELECT blob_path FROM attachments
        WHERE message_id = p_message_id AND blob_path IS NOT NULL
        ON CONFLICT DO NOTHING;
    RETURN QUERY
        SELECT blob_path FROM attachments
        WHERE message_id = p_message_id AND blob_path IS NOT NULL;
    INSERT INTO redactions (message_id, channel_id, created_at, reason)
        VALUES (m.message_id, m.channel_id, m.created_at, p_reason)
        ON CONFLICT (message_id) DO NOTHING;
    DELETE FROM messages WHERE message_id = p_message_id;
END;
$$;

-- The caller holds the member's lock, so none of their messages can be stored meanwhile.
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
    DELETE FROM early_edits WHERE author_id = p_author_id;
    DELETE FROM author_profiles WHERE author_id = p_author_id;
    UPDATE keystore.author_keys
        SET wrapped_key = NULL, destroyed_at = now()
        WHERE author_id = p_author_id AND destroyed_at IS NULL;
    INSERT INTO rights.erasures (author_hash) VALUES (p_author_hash) ON CONFLICT DO NOTHING;
    DELETE FROM rights.opt_outs WHERE author_hash = p_author_hash;
    DELETE FROM authors WHERE author_id = p_author_id;
END;
$$;

-- Retention runs in batches from the application now (Archive.apply_retention).
DROP FUNCTION apply_retention(timestamptz);

CREATE OR REPLACE FUNCTION refuse_removed_message() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM redactions WHERE message_id = NEW.message_id)
       OR EXISTS (SELECT 1 FROM early_deletions WHERE message_id = NEW.message_id)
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
