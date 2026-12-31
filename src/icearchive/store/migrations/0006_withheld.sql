-- 0006_withheld: stored messages whose member replaced the words while the archive could not keep the
-- new ones. The old words are not theirs any more and appear nowhere.
--
-- Only the message's ID: no time, no count, nothing of the new words. In the rights schema, so that a
-- restored archive backup can't bring the old words back.

CREATE TABLE rights.withheld (
    message_id      bigint      PRIMARY KEY CHECK (message_id > 0)
);
