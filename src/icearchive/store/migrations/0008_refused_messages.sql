-- 0008_refused_messages: messages that were read but could not be stored, because the database refused them or
-- nobody understood their shape. The cursor has passed them, so without this only one run's report knew.
--
-- IDs and a time only. Who wrote them is unknown, or the message would have been stored.

CREATE TABLE refused_messages (
    message_id      bigint      PRIMARY KEY CHECK (message_id > 0),
    channel_id      bigint      NOT NULL REFERENCES channels ON DELETE CASCADE,
    refused_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX refused_messages_channel_id_idx ON refused_messages (channel_id, message_id);

-- What was deleted isn't missing any more, whichever way the store learns of it.
CREATE FUNCTION forget_refused_message() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM refused_messages WHERE message_id = NEW.message_id;
    RETURN NULL;
END;
$$;

CREATE TRIGGER redactions_forget_refused AFTER INSERT ON redactions
    FOR EACH ROW EXECUTE FUNCTION forget_refused_message();
CREATE TRIGGER early_deletions_forget_refused AFTER INSERT ON early_deletions
    FOR EACH ROW EXECUTE FUNCTION forget_refused_message();
