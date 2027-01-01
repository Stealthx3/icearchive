# Owner checklist: the test server

**For the owner.** A private Discord server where IceArchive is built and tested (Phases 2–7) before it
goes near the real one. Claude prepared this checklist and has done none of it.

## 1. Create it

- [ ] Discord → **Add a Server → Create My Own → For me and my friends**. Name: `IceArchive Test`.
- [ ] Server Settings → **Safety Setup / Moderation**: verification level Low; explicit content filter on.
- [ ] Don't invite real members. Use a second account of your own if a test needs another member, or an
      account created for testing only.

## 2. Channels

| Channel | Kind | Tests |
| --- | --- | --- |
| `#archive-general` | text | ordinary capture, edits, deletes |
| `#archive-media` | text | attachments, images, files, embeds |
| `#archive-threads` | text, with threads | thread capture |
| `#archive-forum` | forum | forum posts |
| `#not-archived` | text | proves unlisted channels are left alone |
| `#announcements` | announcement | the seven-day notice (Phase 5) |

- [ ] Create these [assumption: names are suggestions].
- [ ] Post a few dozen messages of **made-up** text in each archived channel, with some edits, a deleted
      message, a reply, a pin, an image and a file. No real conversations or personal details.

## 3. Add the bot

- [ ] Use the install link from the [application checklist](discord-application.md#5-install-link-oauth2--url-generator).
- [ ] Check its role has only the permissions listed there.
- [ ] Settings → Advanced → **Developer Mode on** (your Discord client), then right-click the server and
      each archived channel → **Copy ID**. Give the IDs to the IceArchive session (they're public).

## 4. When it's ready

- [ ] Tell the coordinating session: "IceArchive test server ready", with the IDs.

## 5. What the session checks first

Before capture runs on the test server for longer than a try, the IceArchive session finds out how Discord
really answers. The live engine's [design](../design/live-engine.md) rests on these:

**First of all, before anything is captured there:**

- [ ] The list of channels comes with a `Date` header, and it agrees with the times in new message IDs. (The
      public gateway address sends one; checked 31 Dec 2026.)
- [ ] The message content intent is switched off **during** a run: the bot's next question about it is answered
      with no, and nothing is stored empty. (You switch it off and on again in the Developer Portal.)

Then:

- [ ] A history page has no holes: every message between its first and last is in it.
- [ ] Asking for one deleted message says "unknown message". (Status 404 with code 10008. Until this is confirmed, no
      member's message may depend on it.)
- [ ] In a thread started from a message, whether the thread's opening message (type 21) has the same number as that
      message in the parent channel.
- [ ] Asking for one message without the permission to see the channel, or to read its history, says
      something else.
- [ ] What it says for a message in a channel the bot can no longer see at all.
- [ ] What it says for a message in a deleted thread, and in a deleted channel.
- [ ] Without the message content intent, messages come with empty text and no files, and the bot can tell
      beforehand that it lacks the intent. (You switch it off and on again in the Developer Portal.)
- [ ] A message with text and a sticker whose text is removed: whether Discord allows it, and what arrives.
- [ ] Whether an update can lack the field for the edit time altogether. The archive then takes the message for one
      it doesn't understand and hides it. (Discord's documents always show the field, empty if nothing was edited.)
- [ ] **Before the first real message:** the edit time moves only when a member edits the message. Not when a link preview
      appears, when somebody switches the previews off (also a moderator, on another's message), pins the message or
      starts a thread from it. And an event gives the same edit time as a page, to the last digit. (The archive
      decides by it which version is the newer one.)
- [ ] A thread started **without** a message: what its first entry (type 21) looks like, and whether it can be told for
      certain from a thread whose first message was deleted. Until then both have a neutral title.
- [ ] Whether a reply always says who wrote the message it answers. If not, the archive keeps the link only if it has that
      message.
- [ ] Whether updates arrive without an edit time, and whether deleting a channel sends events for its threads.
- [ ] How many requests a second Discord allows for history and for single messages.
- [ ] Whether events are ever lost without the library reporting a gap.
- [ ] What the file server answers for an expired address, and for a deleted file.
- [ ] A member hides a link preview: whether the update comes with an edit time. Without one the archive keeps the
      preview.
- [ ] What the message says that Discord posts when a thread is renamed. The archive takes it for the new name and
      keeps no text of it.
- [ ] What an automatic moderation note holds, and whose words they are. Until then nothing of it is kept.
- [ ] What a reply, a forwarded message and a poll look like, with and without the message content intent.
- [ ] Does an edit's event hold the whole message: author, time written, text, all files?
- [ ] Asked right after an event, does Discord already answer with the new state: for a new message, an edit and a
      deletion? If not, after how many seconds? The archive waits 5 until this is known.
- [ ] Do a message's events always arrive in order: written, edited, deleted?
- [ ] After a short break, are missed events sent again, and does the library say when they aren't?
- [ ] What arrives when the bot loses the right to see a channel, and when it gets it back?
- [ ] What arrives when a thread is created, renamed, archived or made private?
- [ ] When a member is banned and their messages are deleted with it, do deletion events arrive for all of them?
- [ ] How many requests does the whole channel list take, archived threads included? Can all active threads be had in
      one?
