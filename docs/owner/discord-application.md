# Owner checklist: the Discord application

**For the owner.** Claude prepared this checklist and has done none of it. Claude never sees or handles the
bot token. Do these steps in the Discord Developer Portal (`https://discord.com/developers/applications`)
yourself. Portal labels change from time to time; if one here doesn't match, follow the closest one and
tell the IceArchive session.

## 1. A developer team (27 Nov: the application is owned by a team)

- [ ] Developer Portal → **Teams** → **New Team**. Name: `IceSuite` [assumption].
- [ ] Turn on two-factor authentication on your Discord account if it isn't already (teams need it to
      manage applications).
- [ ] Add a second team member only if someone else will help run IceArchive. Not needed for 1.0.

## 2. The application

- [ ] **Applications → New Application**, owner: the team (not your personal account). Name: `IceArchive`.
- [ ] **General Information**: icon from the brand kit (`deployment/discord/avatar-512` in IceArchive's
      brand folder); description: "Archives this server's chat and publishes it yearly as ebooks, with
      members' rights first."
- [ ] **Privacy Policy URL**: leave empty until the policy is final (Phase 8). Discord requires one for
      apps that store user data; the draft is in [`../legal/privacy-policy-draft.md`](../legal/privacy-policy-draft.md).
- [ ] **Terms of Service URL**: optional; leave empty [assumption].
- [ ] Note the **Application ID** for the IceArchive session (it's public; it isn't a secret).

## 3. The bot user

- [ ] **Bot** tab: username `IceArchive`, avatar from the brand kit (same file).
- [ ] **Public Bot: off**, so only the team can add it to servers.
- [ ] **Requires OAuth2 Code Grant: off.**
- [ ] **Reset Token** only when the container host is ready (Phase 2). Paste it straight into
      `secrets/discord_token` on the container host ([Configuration](../CONFIGURATION.md)). Never paste it
      into a chat, an issue, a commit or a Claude session. If it ever leaks, reset it at once.

## 4. Gateway intents (Bot tab → Privileged Gateway Intents)

IceArchive asks for the least it needs [assumption: confirmed again in Phase 2].

| Intent | Privileged | Setting | Why |
| --- | --- | --- | --- |
| Guilds | No | (always on in code) | channels and threads |
| Guild Messages | No | (in code) | message create, edit and delete events |
| **Message Content** | **Yes** | **On** | without it, message text, embeds and attachments arrive empty |
| Server Members | Yes | **Off** | not needed; display names come with messages |
| Presence | Yes | **Off** | not needed |

Discord lets an app with fewer than about 10,000 users (well within one server of under 100 members) turn
privileged intents on itself; a verified app (100 or more servers) needs Discord's approval. IceArchive
stays in one server, so no review is expected. Check the portal's current wording when you switch it on.

## 5. Install link (OAuth2 → URL Generator)

- [ ] Scopes: `bot`, `applications.commands`.
- [ ] Bot permissions [assumption: least for Phases 2–8]:
  - View Channels
  - Read Message History (required: without it Discord returns empty pages instead of an error)
  - Send Messages and Send Messages in Threads (the seven-day notice; command replies)
  - Embed Links (the notice and replies)
  - Attach Files (the download command, if a year is sent as a file)
- [ ] **Not** Administrator, Manage Messages, Manage Channels or any moderation permission.
- [ ] Private threads are archived only if you list one by its own ID. Finding *archived* private threads
      the bot hasn't joined would also need Manage Threads, a moderation permission. Recommended: don't
      grant it; invite the bot to that thread instead. (Discord's documentation, checked 31 Dec 2026.)
- [ ] Use the link only on the **test server** for now ([test server checklist](test-server.md)). The real
      server waits for the seven-day notice (Phase 8).

## 6. Tell the IceArchive session

- [ ] The Application ID and the test server's ID (both public).
- [ ] That the token is in `secrets/discord_token` on the container host (not the token itself).
- [ ] Log in the sitting queue: "Discord application created under the team; test server ready".
