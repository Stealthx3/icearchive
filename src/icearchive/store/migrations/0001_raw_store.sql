-- 0001_raw_store: the raw store, the master copy every book is rebuilt from.
--
-- Members' rights shape this schema (docs/RAW-STORE.md):
--   * Every piece of member content (message text, embeds, attachment names, profiles, attachment blobs)
--     is encrypted by the application with the author's data key. The database holds ciphertext only.
--   * A data key is stored wrapped by a key-encryption key (KEK) that never enters the database.
--   * Wrapped keys live in their own schema, `keystore`, which the archive's backups leave out; the
--     keystore has its own backups with a short, stated retention (docs/RAW-STORE.md, "Backups").
--     Erasure destroys the author's wrapped key in the live database at once. Until the oldest
--     keystore backup taken before the erasure has aged out, restoring that backup together with the
--     KEK could still recover the key; after that, no copy of the key exists, and the author's
--     content in every archive backup, of any age, is unreadable (crypto-shredding).
--   * Erasure deletes the author's rows (messages, profiles, the author) in the live database at once.
--     Archive backups taken before it still hold the plaintext metadata (Discord user ID, times,
--     channels, no content) until they age out under the archive backups' own bounded retention.
--   * A removed message leaves a content-free redaction record: no author, no content.
--
-- Discord IDs (snowflakes) are unsigned 64-bit; every ID so far fits in a signed bigint (they stay
-- below 2^63 until the year 2084), so bigint is used and checked to be positive.

CREATE TABLE guilds (
    guild_id        bigint      PRIMARY KEY CHECK (guild_id > 0),
    name            text        NOT NULL,
    added_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE channels (
    channel_id      bigint      PRIMARY KEY CHECK (channel_id > 0),
    guild_id        bigint      NOT NULL REFERENCES guilds ON DELETE CASCADE,
    parent_id       bigint      NULL,       -- category, or the channel a thread belongs to
    kind            text        NOT NULL CHECK (kind IN
                        ('text', 'announcement', 'forum', 'thread', 'voice_text', 'stage_text')),
    name            text        NOT NULL,   -- channel names are the server's, not a member's
    archived        boolean     NOT NULL DEFAULT false,  -- the admin's list of channels to archive
    retention_days  integer     NULL CHECK (retention_days IS NULL OR retention_days > 0),
    added_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX channels_guild_idx ON channels (guild_id);

-- A member, by Discord user ID. Nothing readable about the person is stored here.
CREATE TABLE authors (
    author_id       bigint      PRIMARY KEY CHECK (author_id > 0),
    is_bot          boolean     NOT NULL DEFAULT false,
    first_seen_at   timestamptz NOT NULL DEFAULT now()
);

-- Per-author data keys, wrapped by a key-encryption key (KEK) held outside the database. The keystore
-- schema is backed up separately from the archive, with a short retention (see the header).
-- After destruction the row stays as a tombstone (key ID and time only) so ciphertext that still
-- names the key, for example in a backup, is known to be unreadable on purpose.
CREATE SCHEMA keystore;

CREATE TABLE keystore.author_keys (
    key_id          uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    author_id       bigint      NULL REFERENCES authors ON DELETE SET NULL,
    kek_id          text        NOT NULL,   -- which KEK wrapped it, by name (for rotation)
    wrapped_key     bytea       NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    destroyed_at    timestamptz NULL,
    CONSTRAINT author_keys_destroyed_means_gone
        CHECK ((wrapped_key IS NULL) = (destroyed_at IS NOT NULL)),
    CONSTRAINT author_keys_live_has_author
        CHECK (destroyed_at IS NOT NULL OR author_id IS NOT NULL)
);
CREATE UNIQUE INDEX author_keys_one_live_per_author
    ON keystore.author_keys (author_id) WHERE destroyed_at IS NULL;

-- Encrypted profile snapshots (user name, display name, avatar hash) as one sealed JSON document.
CREATE TABLE author_profiles (
    author_id       bigint      NOT NULL REFERENCES authors ON DELETE CASCADE,
    captured_at     timestamptz NOT NULL DEFAULT now(),
    key_id          uuid        NOT NULL REFERENCES keystore.author_keys,
    sealed          bytea       NOT NULL,   -- nonce || ciphertext || tag (icearchive.crypto)
    PRIMARY KEY (author_id, captured_at)
);

CREATE TABLE messages (
    message_id      bigint      PRIMARY KEY CHECK (message_id > 0),
    channel_id      bigint      NOT NULL REFERENCES channels ON DELETE CASCADE,
    author_id       bigint      NOT NULL REFERENCES authors,
    created_at      timestamptz NOT NULL,   -- from the snowflake; the book's order
    kind            text        NOT NULL DEFAULT 'default',
    reply_to_id     bigint      NULL,       -- no foreign key: the target may be outside the archive
    pinned          boolean     NOT NULL DEFAULT false,
    capture_source  text        NOT NULL CHECK (capture_source IN ('backfill', 'live')),
    captured_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX messages_channel_time_idx ON messages (channel_id, created_at);
CREATE INDEX messages_author_idx ON messages (author_id);

-- Every version of a message's content. Revision 0 is the original; each edit adds one.
CREATE TABLE message_revisions (
    message_id      bigint      NOT NULL REFERENCES messages ON DELETE CASCADE,
    revision        integer     NOT NULL CHECK (revision >= 0),
    edited_at       timestamptz NULL CHECK (revision = 0 OR edited_at IS NOT NULL),
    key_id          uuid        NOT NULL REFERENCES keystore.author_keys,
    sealed          bytea       NOT NULL,   -- sealed JSON: content, embeds, mentions, stickers
    captured_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (message_id, revision)
);

CREATE TABLE attachments (
    attachment_id   bigint      PRIMARY KEY CHECK (attachment_id > 0),
    message_id      bigint      NOT NULL REFERENCES messages ON DELETE CASCADE,
    key_id          uuid        NOT NULL REFERENCES keystore.author_keys,
    sealed_meta     bytea       NOT NULL,   -- sealed JSON: file name, description
    content_type    text        NULL,
    size_bytes      bigint      NULL CHECK (size_bytes IS NULL OR size_bytes >= 0),
    width           integer     NULL,
    height          integer     NULL,
    blob_path       text        NULL,       -- on the blob volume; the file is sealed with key_id
    blob_sha256     bytea       NULL CHECK (blob_sha256 IS NULL OR length(blob_sha256) = 32),
    fetched_at      timestamptz NULL
);
CREATE INDEX attachments_message_idx ON attachments (message_id);

-- What stands in a removed message's place. Content-free by design: never an author, never content.
CREATE TABLE redactions (
    message_id      bigint      PRIMARY KEY CHECK (message_id > 0),
    channel_id      bigint      NOT NULL REFERENCES channels ON DELETE CASCADE,
    created_at      timestamptz NOT NULL,   -- keeps the removed message's place in the timeline
    reason          text        NOT NULL CHECK (reason IN
                        ('deleted_on_discord', 'member_request', 'member_erasure',
                         'moderator', 'retention')),
    redacted_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX redactions_channel_time_idx ON redactions (channel_id, created_at);

-- Erased members: a keyed hash (HMAC with a secret pepper, computed by the application) so the bot
-- can refuse to capture them again without keeping their Discord ID.
CREATE TABLE erasures (
    author_hash     bytea       PRIMARY KEY CHECK (length(author_hash) = 32),
    erased_at       timestamptz NOT NULL DEFAULT now()
);

-- Members' requests (deletion, erasure, download), tracked without content or IDs.
CREATE TABLE rights_requests (
    request_id      uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    kind            text        NOT NULL CHECK (kind IN ('delete', 'erase', 'download')),
    requester_hash  bytea       NOT NULL CHECK (length(requester_hash) = 32),
    requested_at    timestamptz NOT NULL DEFAULT now(),
    completed_at    timestamptz NULL,
    status          text        NOT NULL DEFAULT 'open'
                        CHECK (status IN ('open', 'done', 'refused')),
    items           integer     NULL CHECK (items IS NULL OR items >= 0)
);

CREATE TABLE retention_runs (
    run_id          bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ran_at          timestamptz NOT NULL DEFAULT now(),
    channel_id      bigint      NOT NULL REFERENCES channels ON DELETE CASCADE,
    cutoff          timestamptz NOT NULL,
    redacted        integer     NOT NULL CHECK (redacted >= 0)
);

-- Backfill progress per channel, so a restart resumes without gaps or duplicates.
CREATE TABLE capture_cursors (
    channel_id          bigint      PRIMARY KEY REFERENCES channels ON DELETE CASCADE,
    oldest_message_id   bigint      NULL,
    backfill_done       boolean     NOT NULL DEFAULT false,
    updated_at          timestamptz NOT NULL DEFAULT now()
);

-- Remove one message and leave a content-free record in its place, in one step.
-- Revisions and attachment rows go with the message (ON DELETE CASCADE); the application removes the
-- sealed blob files it returns. Returns the blob paths to delete.
CREATE FUNCTION redact_message(p_message_id bigint, p_reason text)
RETURNS SETOF text
LANGUAGE plpgsql AS $$
DECLARE
    m messages%ROWTYPE;
BEGIN
    SELECT * INTO m FROM messages WHERE message_id = p_message_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN;
    END IF;
    RETURN QUERY
        SELECT blob_path FROM attachments
        WHERE message_id = p_message_id AND blob_path IS NOT NULL;
    INSERT INTO redactions (message_id, channel_id, created_at, reason)
        VALUES (m.message_id, m.channel_id, m.created_at, p_reason)
        ON CONFLICT (message_id) DO NOTHING;
    DELETE FROM messages WHERE message_id = p_message_id;
END;
$$;

-- Erase a member: redact every message, delete profiles, destroy every key, record the keyed hash,
-- and delete the author row. Returns the blob paths to delete.
CREATE FUNCTION erase_author(p_author_id bigint, p_author_hash bytea)
RETURNS SETOF text
LANGUAGE plpgsql AS $$
DECLARE
    mid bigint;
BEGIN
    FOR mid IN SELECT message_id FROM messages WHERE author_id = p_author_id FOR UPDATE LOOP
        RETURN QUERY SELECT * FROM redact_message(mid, 'member_erasure');
    END LOOP;
    DELETE FROM author_profiles WHERE author_id = p_author_id;
    UPDATE keystore.author_keys
        SET wrapped_key = NULL, destroyed_at = now()
        WHERE author_id = p_author_id AND destroyed_at IS NULL;
    INSERT INTO erasures (author_hash) VALUES (p_author_hash) ON CONFLICT DO NOTHING;
    DELETE FROM authors WHERE author_id = p_author_id;
END;
$$;

-- Redact messages older than each archived channel's retention, and log the run.
-- Returns the blob paths to delete.
CREATE FUNCTION apply_retention(p_now timestamptz DEFAULT now())
RETURNS SETOF text
LANGUAGE plpgsql AS $$
DECLARE
    c record;
    mid bigint;
    n integer;
BEGIN
    FOR c IN SELECT channel_id, retention_days FROM channels
             WHERE retention_days IS NOT NULL LOOP
        n := 0;
        FOR mid IN SELECT message_id FROM messages
                   WHERE channel_id = c.channel_id
                     AND created_at < p_now - make_interval(days => c.retention_days) LOOP
            RETURN QUERY SELECT * FROM redact_message(mid, 'retention');
            n := n + 1;
        END LOOP;
        INSERT INTO retention_runs (ran_at, channel_id, cutoff, redacted)
            VALUES (p_now, c.channel_id, p_now - make_interval(days => c.retention_days), n);
    END LOOP;
END;
$$;
