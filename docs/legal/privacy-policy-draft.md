# IceArchive privacy policy — DRAFT

> **DRAFT. Not in force, not published, not legal advice.** Claude wrote this from the IceSuite master
> plan for the owner to review. Text in [brackets] is for the owner to fill in. The final version is
> published before the seven-day notice (Phase 8) and linked from the Discord application.

_Last updated: [date]_

## Who we are

IceArchive is a bot run by [the server owner's public name or the server's name] for the Discord server
[server name] (the "server"). It keeps an archive of selected channels and publishes it once a year as
ebooks for the server's members. Contact for anything in this policy: [role contact address].

## What we collect

From the channels the server's admins choose to archive, and only those:

- your messages: text, replies, embeds and attachments (images and files). Of forwarded messages, polls, stickers
  and buttons we keep only that there was one, not what it said. When you edit a
  message, we keep only the latest version; an attachment you remove in an edit is removed here too;
- the time of each message and its channel;
- your Discord user ID, user name, display name and avatar, as they appear with your messages.

We don't collect messages from other channels, direct messages, messages posted by bots or webhooks,
your server membership list, your presence or activity, or anything from other servers.

A thread started from one of your messages often has your words as its name, even if somebody else started it. The
archive removes that name when the message goes.

When someone mentions you, we store the mention as a code that only the archive can link to you, never
your ID or name. Your words that another member quoted in their own message stay, as part of their message.

## Why

To keep the server's history and publish it to members as yearly books. We use your messages for nothing
else: no advertising, no profiling, no training of AI models, no sale.

## How it's protected

- Your messages, attachments and profile are encrypted with a key that belongs to you alone before they're
  stored. The key that unlocks it is kept apart from the archive.
- The archive runs on [the owner's] own server, on a private network. Backups are encrypted.
- Only [the owner] can manage the archive, through a panel behind sign-in.

## Where it goes

- The yearly books are uploaded to IceTome, the server's own library, readable by [members of the server /
  the people the owner gives access].
- Encrypted backups are kept by [backup service]. They can't read your messages.
- Nobody else receives your data.

## Your choices

- **Before each yearly book**, we announce it in the server at least seven days ahead.
- **Delete a message:** delete it on Discord, or use [the deletion command]. It's removed from the archive
  and from the next edition of the books; a blank marker stays where it was, without your name or words.
- **Leave the archive:** use [the command]. Everything we have from you is deleted; the next section says what that means.
- **Download:** any member can download a published year with [the download command].
- Questions or requests: [role contact address]. We answer within [30] days.

## Leaving the archive

You can leave the archive at any time with [the command]. We then delete everything we have from you: your messages with
their files, your names and avatar, your Discord ID, and the key your data was encrypted with. Where others mentioned you,
the archive shows "someone". A thread started from a message of yours loses its name.

So that conversations stay readable, the archive shows "Someone wrote something here" in those places, also for what you
write later. For that we keep only the place: which channel, and after which message. We don't keep what you wrote, the exact
time, how often, or that it was you; the times of the messages around it do show roughly when. To put the placeholder there,
the bot does receive your new messages; it drops them when their turn comes, normally within moments. What you wrote just
before leaving can be in the program's memory as long, too: at most an hour. It is never stored.

We also keep a scrambled code made from your Discord ID. We need it to recognise that you left; only somebody with the
archive's secret key and your Discord ID could match it to you. If you come back, we add when that was.

**This can't be undone.** If you come back, we archive what you write from then on. What you wrote before stays removed, also if
you edit it. You can also ask us to make it final; then you can't come back.

Single message numbers can remain, without your name or words, and without a note that the message was yours: if a
thread was started from it, because the thread has the same number; if it was deleted before you left, as the marker for a
deleted message; and if we deleted it at your request. If the bot receives a deletion, it can note that message's number for about
a day. If it receives a message or a change it can't read, it notes the number until it can read the message, or the message is
deleted. Usually that is soon, but it has no fixed end. And if somebody replied to a message of yours that the archive never
received, their reply can keep its number.

What we can't promise: your words stay where somebody else typed or quoted them, and so does your name where somebody typed
it out. Books and copies made before stay as they are. Anyone who can still read the channel on Discord can see who wrote
in a place, and in a small server people may guess.

Backups: your texts and files can't be opened any more after [7] days. Within [35] days the last backup with your Discord
ID and the times of your messages is deleted. If we restore the archive from a backup before that, your data is removed
again before anything is shown.

## How long we keep it

As long as the server keeps the archive, unless a channel has a shorter retention period [list, if any].
If the archive closes, every key is destroyed and the archive deleted.

Backups are kept for [35] days. If the archive is ever restored from one:

- the newest list of members who left always applies: their data is removed again before anything is shown;
- a message we deleted here at your request stays deleted (below);
- a single message you deleted on Discord after that backup was made is in the restored data at first. Nothing is shown
  before the archive was compared with Discord, and then it is removed again.

If we delete a message here at your request while it's still on Discord, we keep the message's number, without your name
or words, so that it stays deleted.

## Children

Discord requires its users to be at least 13 (or older where local law says so). [Owner: state the
server's own age rule.]

## Changes

We'll announce changes to this policy in the server before they take effect.
