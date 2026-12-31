-- 0011_hidden_names: restoring an older archive backup doesn't show a hidden thread name again
-- (docs/design/marks-and-restores.md, "Hidden thread names").
--
-- A thread started from a message often has its words as a name. Once the message was withheld the name is hidden
-- until the thread is renamed (0007), also when the mark is gone. But only the archive's own row says so, and a
-- backup from before knows nothing of it.

-- When a thread's name was hidden: an ID and a time. In the rights schema, whose newest copy wins on a restore. No
-- foreign key, because it outlives one. IF NOT EXISTS: a newer rights backup already has it.
CREATE TABLE IF NOT EXISTS rights.hidden_names (
    thread_id       bigint      PRIMARY KEY CHECK (thread_id > 0),
    hidden_at       timestamptz NOT NULL
);

-- The same time in the archive's own row; it stays when the thread is renamed. A restored row that has it knows
-- whether its name is hidden. One without it, or with an earlier time, is from before.
ALTER TABLE channels ADD COLUMN name_hidden_at timestamptz NULL;

-- By trigger, so that nothing that hides a name can forget it.
CREATE FUNCTION note_hidden_name() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.name_hidden AND (TG_OP = 'INSERT' OR NOT OLD.name_hidden) THEN
        NEW.name_hidden_at := now();
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER channels_note_hidden_name BEFORE INSERT OR UPDATE ON channels
    FOR EACH ROW EXECUTE FUNCTION note_hidden_name();

-- In a trigger of its own, after the row: an INSERT that ends as an update (ON CONFLICT) isn't one.
CREATE FUNCTION remember_hidden_name() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.name_hidden AND (TG_OP = 'INSERT' OR NOT OLD.name_hidden) THEN
        INSERT INTO rights.hidden_names VALUES (NEW.channel_id, NEW.name_hidden_at)
            ON CONFLICT (thread_id) DO UPDATE SET hidden_at = EXCLUDED.hidden_at;
    END IF;
    RETURN NULL;
END;
$$;
CREATE TRIGGER channels_remember_hidden_name AFTER INSERT OR UPDATE ON channels
    FOR EACH ROW EXECUTE FUNCTION remember_hidden_name();

-- Names hidden before this migration. When isn't known, so it counts from now, which is only longer.
UPDATE channels SET name_hidden_at = now() WHERE name_hidden;
INSERT INTO rights.hidden_names SELECT channel_id, name_hidden_at FROM channels WHERE name_hidden
    ON CONFLICT DO NOTHING;
