-- 0002_capture_rights: what capture needs to keep members' rights.
--
-- * The `rights` schema holds the exclusion lists (erasures, opt-outs) and the check values of the
--   pepper and the KEK. Like `keystore`, it is backed up apart from the archive, and the newest copy
--   always wins on a restore, so an old archive backup can't bring back an erased or opted-out
--   member. Capture refuses to start without it (icearchive.store.archive).
-- * Early markers catch a deletion or an edit that arrives before its message is stored (a backfill
--   page in flight). They hold no content: an early edit is sealed with the author's key.
-- * Blob files to delete are queued in the same transaction that drops their rows, and swept until done.
-- * A trigger refuses to store a message that has a redaction record or an early deletion.

CREATE SCHEMA rights;

ALTER TABLE erasures SET SCHEMA rights;

CREATE TABLE rights.opt_outs (
    author_hash     bytea       PRIMARY KEY CHECK (length(author_hash) = 32),
    opted_out_at    timestamptz NOT NULL DEFAULT now()
);

-- Check values: a keyed hash of a fixed text under the pepper, and a value sealed under each KEK.
-- A changed pepper would silently empty both exclusion lists; capture refuses to start instead.
CREATE TABLE rights.key_checks (
    name            text        PRIMARY KEY,
    value           bytea       NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now()
);

-- A deletion seen before its message was stored. Content-free: IDs, reason, time.
CREATE TABLE early_deletions (
    message_id      bigint      PRIMARY KEY CHECK (message_id > 0),
    channel_id      bigint      NOT NULL,
    reason          text        NOT NULL CHECK (reason IN
                        ('deleted_on_discord', 'member_request', 'member_erasure',
                         'moderator', 'retention')),   -- as in redactions, which it becomes
    seen_at         timestamptz NOT NULL DEFAULT now()
);

-- An edit seen before its message was stored, sealed with the author's key.
CREATE TABLE early_edits (
    message_id      bigint      PRIMARY KEY CHECK (message_id > 0),
    author_id       bigint      NOT NULL REFERENCES authors ON DELETE CASCADE,
    edited_at       timestamptz NOT NULL,
    key_id          uuid        NOT NULL REFERENCES keystore.author_keys,
    sealed          bytea       NOT NULL,   -- sealed JSON: payload and the attachment IDs kept
    seen_at         timestamptz NOT NULL DEFAULT now()
);

-- Sealed files whose rows are gone; removed from the blob volume after the commit, retried until done.
CREATE TABLE blob_garbage (
    blob_path       text        PRIMARY KEY,
    queued_at       timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE messages ADD COLUMN edited_at timestamptz NULL;

CREATE FUNCTION refuse_removed_message() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM redactions WHERE message_id = NEW.message_id)
       OR EXISTS (SELECT 1 FROM early_deletions WHERE message_id = NEW.message_id) THEN
        RAISE EXCEPTION 'message % was removed and is not stored again', NEW.message_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER messages_refuse_removed BEFORE INSERT ON messages
    FOR EACH ROW EXECUTE FUNCTION refuse_removed_message();

-- Queue a removed message's files in the same transaction.
CREATE OR REPLACE FUNCTION redact_message(p_message_id bigint, p_reason text)
RETURNS SETOF text
LANGUAGE plpgsql AS $$
DECLARE
    m messages%ROWTYPE;
BEGIN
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

-- Erasure now uses the rights schema and also drops early edits and markers' content.
CREATE OR REPLACE FUNCTION erase_author(p_author_id bigint, p_author_hash bytea)
RETURNS SETOF text
LANGUAGE plpgsql AS $$
DECLARE
    mid bigint;
BEGIN
    FOR mid IN SELECT message_id FROM messages WHERE author_id = p_author_id FOR UPDATE LOOP
        RETURN QUERY SELECT * FROM redact_message(mid, 'member_erasure');
    END LOOP;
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
