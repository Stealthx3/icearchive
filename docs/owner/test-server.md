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
