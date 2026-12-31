# Operator's guide

For whoever runs IceArchive. It grows with the parts it describes; what is here is built.

## When a member asks for something

A member's own request works **at once**: leaving the archive and erasing their data act on it directly. They
wait at most for a write of that member already in progress. A book already published keeps what it has until
its next edition. (The commands for members come with Phase 3.)

## Channels on and off the list

`discord.channels` in the settings file is the list.

- **Taking a channel off** stops capturing it at the next run. What is stored stays, and messages deleted on
  Discord still go.
- **A run is needed between taking a channel off and putting it back.** The archive learns about it only when a
  run starts. Without one in between, it looks as if the channel had been listed all the time, and what was
  posted meanwhile is captured. The run may fail to reach Discord; that is enough.
- **Putting it back** captures from then on. What was posted in between is passed over: members may have written
  there because it wasn't archived. The gap starts at the last run that saw the channel listed, because the
  archive can't know when exactly you took it off.
- **Every report names every gap**, with the channel and both times. You can have a gap read after all; there is
  no command for that yet.
- **A private thread** is captured only if you list its own ID.

## What a run needs

- The bot's **message content intent**. Without it a run stops at once and reads nothing.
- **Read Message History** in every listed channel. Without it the channel is reported as unreadable, and
  nothing is removed.
- **Discord's time**, which comes with its answers. Without it nothing is read. If it and this machine's clock
  are more than an hour apart, the run stops and says so: check the machine's clock.
