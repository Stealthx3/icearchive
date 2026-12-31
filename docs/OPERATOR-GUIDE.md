# Operator's guide

For whoever runs IceArchive. It grows with the parts it describes; what is here is built.

## When a member asks for something

A member's own request works **at once**: leaving the archive and erasing their data act on it directly. They
wait at most for a write of that member already in progress. A book already published keeps what it has until
its next edition. (The commands for members come with Phase 3.)

Until then you do it for them. **Act only on a request made from the member's own Discord account**; the commands can't
check that. Copy the ID there: right-click the member → **Copy User ID** (needs Developer Mode).

| Command | What it does |
| --- | --- |
| `icearchive member stop` | nothing new of the member is archived; what is stored stays |
| `icearchive member start` | archives them again from now on; what they wrote meanwhile is never read |
| `icearchive member erase` | removes everything of theirs and never archives them again. **Can't be undone** |

- With Docker: `docker compose run --rm bot member erase`, for example. Always the `bot` service, because only it has
  the file volume; elsewhere `erase` refuses.
- They run beside the bot and ask for the ID, twice. You don't see it while you type or paste: a container's terminal ends
  up in Docker's log, and a command line in your shell's history. Both would keep the ID after an erasure.
- They show how much is stored before anything happens, never an ID, a name or words. That much can be in Docker's log.
- If nothing is stored from an ID, they ask whether it is the right one. A member may ask before they ever wrote.
- **Back up the `rights` schema right after each of them.** A restore with an older one wouldn't know of it.
- Backups made before an erasure still hold the data until they age out.

A member who left the archive keeps what was stored before, unless they ask for it to be erased. If they **edit**
one of those messages on Discord while they are out, the archive doesn't keep the new words and stops showing the
old ones. After they come back, editing the message once more brings it back.

## Channels on and off the list

`discord.channels` in the settings file is the list.

- **Taking a channel off** stops capturing it at the next run. What is stored stays, and a
  message that is already stored still takes a newer text when a run comes across it.
- **A run is needed between taking a channel off and putting it back.** The archive learns about it only when a
  run starts. Without one in between, it looks as if the channel had been listed all the time, and what was
  posted meanwhile is captured. The run may fail to reach Discord, and still
  counts. It doesn't count if it couldn't reach the database, if another run was reading, or if its report
  lists "unlisting" as skipped.
- **Putting it back** captures from then on. What was posted in between is passed over: members may have written
  there because it wasn't archived. The gap starts at the last run that saw the channel listed, because the
  archive can't know when exactly you took it off.
- **Every report names every gap**, with the channel and both times. You can have a gap read after all, for the
  channel with its public threads; ask for the channel, not for such a thread. There is no command for that yet.
- **A private thread** is captured only if you list its own ID.
- **A channel the bot can't see at all** is reported as missing, not as unreadable.
- **If a report counts refused messages, malformed channels or new fields**, Discord probably changed something. The
  messages aren't in the archive. Every report names their IDs (`messages_not_stored`) until they are. A stored
  message with a newer version that couldn't be read is named apart (`messages_outdated`): its old text is in the
  archive, but isn't shown. Report it to the developer; nothing in the report holds anybody's words.

## What is deleted on Discord

**Today** the archive notices only when a whole channel or thread is deleted. It doesn't notice yet when a
member deletes a single message there, in any channel, on the list or not. That comes with the live engine, and
members' real messages aren't read before the check that finds such deletions exists and is tested.

## Backups

**Don't restore a backup by hand** until the restore command exists. Without it the archive doesn't notice, and shows
what was deleted or replaced since that backup.

**Back up the `rights` schema right after every update that runs a migration.** A rights backup from before it can lack
a table that the archive counts on. Beside such an archive the program would stop with an error when it stores a
channel.

Set `[backups] archive_days` **before the first real message**. It is the age, in days, of the oldest backup of the
archive that could still be restored. If your backup service counts backups instead of days, or cleans up less than
once a day, take the oldest one there can ever be. `icearchive config check` says so if nothing is set.

- The archive uses it to decide when it may forget that a message must not come back. It adds three days: one because
  some records hold only the day, one for a service that cleans up once a day, one for the time a backup takes.
- If the number is too small, a restore can show words that a member has replaced.
- Raising it later doesn't bring back marks that already ended. Raise it here before the service keeps more, and lower
  it only once the older backups are gone.

## What a run needs

- The bot's **message content intent**. Without it a run reads nothing. If you switch it off
  during a run, the run stops before it stores an empty message, and the next one goes on from there.
- **Read Message History** in every listed channel. Without it the channel is reported as unreadable, and
  nothing is removed.
- **Discord's time**, which comes with its answers. Without it nothing is read. If it and this machine's clock
  are more than an hour apart, the run stops and says so: check the machine's clock.

## Known limits

- If the message content intent is switched off and on again within the moment in which one page is read, a
  message may be stored empty. Discord's answers don't show it.
