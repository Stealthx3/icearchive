-- 0011_hidden_names: restoring an older archive backup doesn't show a hidden thread name again
-- (docs/design/marks-and-restores.md, "Hidden thread names").
--
-- A thread started from a message often has its words as a name. Once the message was withheld the name is hidden
-- until the thread is renamed (0007), also when the mark is gone. But only the archive's own row says so, and a
-- backup from before knows nothing of it.

-- How often a thread's name was hidden, and the day it last was. In the rights schema, whose newest copy wins on a
-- restore. The day only: the time would say when a member edited the message. No foreign key, because it outlives
-- one. IF NOT EXISTS: a newer rights backup already has it.
CREATE TABLE IF NOT EXISTS rights.hidden_names (
    thread_id       bigint      PRIMARY KEY CHECK (thread_id > 0),
    hidings         integer     NOT NULL CHECK (hidings > 0),
    hidden_on       date        NOT NULL        -- in UTC
);

-- The same count in the archive's own row; it stays when the thread is renamed. A restored row with a lower one is
-- from before the name was last hidden. A count, because no clock can set it back.
ALTER TABLE channels ADD COLUMN name_hidings integer NOT NULL DEFAULT 0;

-- By trigger, so that nothing that hides a name can forget it. It never counts below what rights knows.
CREATE FUNCTION note_hidden_name() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.name_hidden AND (TG_OP = 'INSERT' OR NOT OLD.name_hidden) THEN
        NEW.name_hidings := 1 + coalesce(NEW.name_hidings,
            (SELECT h.hidings FROM rights.hidden_names h WHERE h.thread_id = NEW.channel_id));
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
        INSERT INTO rights.hidden_names AS h
            VALUES (NEW.channel_id, NEW.name_hidings, (now() AT TIME ZONE 'UTC')::date)
            ON CONFLICT (thread_id) DO UPDATE
            SET hidings = EXCLUDED.hidings, hidden_on = greatest(h.hidden_on, EXCLUDED.hidden_on);
    END IF;
    RETURN NULL;
END;
$$;
CREATE TRIGGER channels_remember_hidden_name AFTER INSERT OR UPDATE ON channels
    FOR EACH ROW EXECUTE FUNCTION remember_hidden_name();

-- Names hidden before this migration. If rights knows the thread already, this is an older archive: its row keeps
-- the count 0, so that it doesn't look newer than it is. The day isn't known, so it is today, which is only longer.
UPDATE channels c SET name_hidings = 1 WHERE c.name_hidden
    AND NOT EXISTS (SELECT 1 FROM rights.hidden_names h WHERE h.thread_id = c.channel_id);
INSERT INTO rights.hidden_names
    SELECT channel_id, name_hidings, (now() AT TIME ZONE 'UTC')::date FROM channels WHERE name_hidings > 0;
