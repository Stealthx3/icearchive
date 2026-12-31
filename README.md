# IceArchive

![IceArchive](docs/images/readme-banner-dark.png)

IceArchive keeps one Discord server's conversations for its members. Its bot captures the channels the
server's admin lists into a raw store, and once a year it publishes each archived channel as an ebook into
IceTome, where members read it. Members' rights come first: any member can remove their messages, and
removal is real, down to the encryption keys. It is part of IceSuite.

> **Status:** Phase 1 (the IceTome spike) done in the lab, at its gate. Nothing runs against a Discord server
> yet. See [the plan](docs/PLAN.md).

## Goals

- A faithful raw store of one server's listed channels, captured by backfill and live, that every book is
  rebuilt from.
- Yearly books in six templates (Glacier first, then Chat, Paperback, Yearbook, Transcript and Gallery),
  with media and volumes, valid under EPUBCheck, published into IceTome after a seven-day public notice.
- Members' rights first: a deletion command for every member, content-free redaction records,
  per-author encryption keys destroyed on deletion, retention jobs and a shutdown procedure.
- Done means 1.0: all nine phases of [the plan](docs/PLAN.md), with all six templates.

## Screenshots

![Mockup: how IceArchive fits between Discord and IceTome](docs/images/architecture.svg)

*Mockup.* The IceArchive bot reads the listed channels into the raw store (PostgreSQL, with every
member's content sealed under that member's own key). Once a year the renderer builds the books and
uploads them to IceTome. Real screenshots replace this as the books and the web panel land.

## Features

- Raw store schema for messages, edits, attachments, redaction records, per-author keys, retention and
  members' requests.
- Per-author envelope encryption; destroying an author's key makes their content unreadable everywhere.
- Settings file with secrets by reference only (files, never inline values).
- Containers for the bot and PostgreSQL.
- Backfill and live capture by the IceArchive bot *(planned)*.
- A deletion command any member can use *(planned)*.
- Yearly books in six templates, uploaded to IceTome *(planned)*.
- A seven-day public notice before each yearly run *(planned)*.
- A web panel for the owner behind IceSuite sign-in *(planned)*.
- A download command any member can use for a published year *(planned)*.

## Documentation

- [Plan](docs/PLAN.md): the nine phases, exit tests and gates
- [IceTome spike](docs/spikes/icetome.md): publishing into IceTome, proven in the lab
- [Decision & action log](docs/DECISIONS.md)
- [Changelog](docs/CHANGELOG.md)
- [Raw store](docs/RAW-STORE.md): the schema and how it keeps members' rights
- [Configuration](docs/CONFIGURATION.md): settings and secrets by reference
- [Deployment](docs/DEPLOYMENT.md): containers
- [Operator's guide](docs/OPERATOR-GUIDE.md): the channel list, gaps, and what a run needs
- [Development](docs/DEVELOPMENT.md): tools, checks and tests
- [Lab](docs/LAB.md) and [usage plan](docs/USAGE-PLAN.md)
- Owner checklists: [Discord application](docs/owner/discord-application.md),
  [test server](docs/owner/test-server.md), [Discord developer duties](docs/owner/discord-developer-duties.md)
- [Privacy policy (draft)](docs/legal/privacy-policy-draft.md)
- Standards in force: [docs/standards/](docs/standards/)

## Development

```bash
uv sync --all-extras
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```

PostgreSQL tests run with `ICEARCHIVE_TEST_DSN` set; see [Development](docs/DEVELOPMENT.md).

## License

[GNU Affero General Public License v3.0](LICENSE).
