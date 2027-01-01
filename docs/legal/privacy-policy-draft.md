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

If you leave the archive and then edit an older message, we don't keep your new words, and we remove your old ones for
good, with the message's files. To see that they changed, the archive compares them for a moment; it stores nothing
about that. Your message keeps its place and shows "[text removed: edited by the member]". For that
the archive notes that this message was changed, not when or how. If you come back, that alone restores nothing. If you
then edit the message once more, the new text appears.

A thread started from one of your messages often has your words as its name, even if somebody else started it. The
archive removes that name too when your words are removed like this, when you delete the message, or when you erase your
data.

When someone mentions you, we store the mention as a code that only the archive can link to you, never
your ID or name. If you erase your data, the archive no longer holds anything that links that code to
you; only someone with both the archive's secret key and your Discord ID could work it out. Your words that
another member quoted in their own message stay, as part of their message.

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
- **Erase everything:** use [the erasure command]. All your messages are removed, your key is destroyed,
  and the bot stops archiving you. Erasure can't be undone. Your messages leave the live archive at
  once. Within [7] days the last copy of your key is gone, so even older backups can't be read. Within
  [35] days the last backups holding your Discord ID and when you posted (never what you wrote) are
  deleted.
- **Download:** any member can download a published year with [the download command].
- Questions or requests: [role contact address]. We answer within [30] days.

## How long we keep it

As long as the server keeps the archive, unless a channel has a shorter retention period [list, if any].
If the archive closes, every key is destroyed and the archive deleted.

Backups are kept for [35] days. If the archive is ever restored from one:

- the newest list of members who opted out or erased their data always applies: opted-out members aren't
  archived again, and erased members' data is removed again before the archive starts;
- a message we deleted here at your request stays deleted (below);
- a single message you deleted on Discord after that backup was made can come back, because the backup still holds
  it. [Owner: how members are told about a restore, so they can delete such a message again.] Once the
  backup is [35] days old it's gone, and so is that copy.

If we delete a message here at your request while it's still on Discord, we keep the message's number, without your name
or words, so that it stays deleted.

If you edit an archived message while you're opted out, we remove its old text and note the message's number, so that
no backup brings the text back. Backups made before that hold the old text, encrypted, until they are [35] days old; if
the archive is restored from one, the text is removed again before anything is shown. Once the message is removed, by you or with an erasure, that note is deleted within
[39] days. If the archive is restored from a backup in the meantime, it can take that long again.

If you edit, while you're opted out, a message that the archive doesn't hold yet, it notes that message's number for 24
hours, so that an older version still on its way isn't shown. No backup holds that note.

If we remove the name of a thread started from your message, the archive also notes the thread's number, how often its
name was hidden, and the day it last was. That note is deleted [39] days after
that day at the latest, or after the last restore from a backup if that was later.

## Children

Discord requires its users to be at least 13 (or older where local law says so). [Owner: state the
server's own age rule.]

## Changes

We'll announce changes to this policy in the server before they take effect.
