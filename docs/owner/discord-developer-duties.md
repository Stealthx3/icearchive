# Owner checklist: Discord developer duties

**For the owner.** Running a bot binds you to Discord's **Developer Terms of Service** and **Developer
Policy**. The master plan (27 Nov) names four duties that shape IceArchive: a privacy policy, deletion on
request, limited retention, and encryption at rest. This page maps each to how IceArchive meets it.

> **Read the current terms yourself before launch.** Claude could not fetch the live Developer Terms or
> Developer Policy (Discord's help site refuses automated readers), so this page doesn't quote them, and
> lines marked **[verify]** come from the master plan or general knowledge, not from the current text.
> Note each document's "last updated" date in the log line at the end.
>
> - Developer Terms of Service: `https://support-dev.discord.com/hc/en-us/articles/8562894815383`
> - Developer Policy: `https://support-dev.discord.com/hc/en-us/articles/8563934450327`
> - Message Content intent policy: `https://support-dev.discord.com/hc/en-us/articles/5324827539479`

## Duties and how IceArchive meets them

| Duty | IceArchive | Phase | Status |
| --- | --- | --- | --- |
| A privacy policy, linked from the app (master plan) | [Draft](../legal/privacy-policy-draft.md); URL set in the portal before launch | 8 | Draft |
| Delete a user's data on request (master plan) | Deletion command for every member; erasure destroys the author's key; content-free redaction records | 3 | Schema done |
| Limited retention (master plan) | Per-channel retention jobs; a shutdown procedure | 3 | Schema done |
| Encryption at rest (master plan) | Per-author AES-256-GCM; key-encryption key outside the database; ciphertext in backups | 0, 2 | Module done |
| Use message content only for the app's stated purpose [verify] | Content is used only to build the server's own books | all | By design |
| Don't sell or share user data with third parties [verify] | Data goes only to IceTome (the server's own library) and the outside backup service, encrypted | 5 | By design |
| Ask for only the intents and permissions needed [verify] | Message Content only among privileged intents; no moderation permissions | 2 | [Checklist](discord-application.md) |
| Keep the token and data secure; report a breach [verify] | Secrets as files; database on an internal network; read-only containers | 0 | Done in Phase 0 |
| Honour Discord deletions [verify] | A message deleted on Discord becomes a redaction record (`deleted_on_discord`) | 2 | Schema done |
| Users' age and consent | The plan assumes members consented to an archive outside Discord; the seven-day notice before each run | 8 | **Owner** |

## Questions only the owner can answer

- [ ] **Is publishing members' messages as books allowed?** The Developer Policy limits what an app may do
      with message content. The plan's answer is consent plus member control (deletion, erasure, notice).
      Read the policy's sections on message content and data use with this in mind. **[verify]**
- [ ] **Consent.** How members agreed (a pinned rules message, a role, a reaction?) and where that's
      recorded. Recommendation: a pinned rules message plus the seven-day notice, both linking the policy.
- [ ] **Who is the contact for privacy requests** (the policy needs one): a role address, not a personal
      one.
- [ ] **Backups.** Which outside service, and whether it's in your region.

## Log

- [ ] Developer Terms read; last updated: ______
- [ ] Developer Policy read; last updated: ______
- [ ] Answers to the questions above given to the IceArchive session.
