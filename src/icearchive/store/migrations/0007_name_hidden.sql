-- 0007_name_hidden: a thread started from a message often has the message's words as its name. Once that
-- message was withheld, the name stays hidden until the thread is renamed. The mark itself can go: with a newer
-- edit, with the member's erasure, or because it expired. None of these renames the thread.

ALTER TABLE channels ADD COLUMN name_hidden boolean NOT NULL DEFAULT false;

-- A post in a forum or media channel has its first message's ID too, but its title is a text of its own.
UPDATE channels c SET name_hidden = true
 WHERE c.kind = 'thread' AND is_withheld(c.channel_id)
   AND NOT EXISTS (SELECT 1 FROM channels p WHERE p.channel_id = c.parent_id AND p.kind = 'forum');

COMMENT ON FUNCTION is_withheld(bigint) IS
    'Must stay STABLE: it then sees the same snapshot as the query that calls it. As VOLATILE it would take a'
    ' newer one, and a mark that went meanwhile would let the old words through. NULL counts as not withheld:'
    ' after an outer join, coalesce it.';
