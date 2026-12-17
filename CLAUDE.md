# CLAUDE.md — icearchive

IceArchive archives one Discord server's chat into a raw store (PostgreSQL) and publishes it yearly into
IceTome as ebooks. Read this file, `docs/DECISIONS.md` and `docs/PLAN.md` before changing anything.

## Standards in force

Vendored under `docs/standards/`:

- `docs/standards/REPO-STRUCTURE-STANDARD.md` (v1.1)
- `docs/standards/PII-REDACTION-STANDARD.md` (v1)
- `docs/standards/VM-LAB-STANDARD.md` (v1.4)
- `docs/standards/TOKEN-USAGE-OPTIMIZATION-STANDARD.md` (v1.3)

## Rules

- **Members' rights first.** Member content is sealed with the author's key before it reaches the
  database; redaction records stay content-free (no author, no content). A test guards both.
- **Secrets by reference only.** Settings name secret files; never put a token, password or key in the
  repository, a settings file, the environment, a log or a message. Never handle the real ones.
- **No bot against a real server** until the owner says so; Phase 0 has no bot.
- **Placeholders.** Synthetic IDs and names in tests and docs (PII Redaction Standard §5).
- **Lab.** Services and containers run in a lab guest via `scripts/lab.sh` (`docs/LAB.md`); unit tests
  that need no services may run on the host in `.venv`. At most 3 lab guests on the host.
- **Git.** Branch `<type>/<kebab-case>`, Conventional Commits, never commit on `main`. Identity:
  Stealthx3 with the GitHub no-reply address. Log owner decisions in `docs/DECISIONS.md` in the same commit.
- **Checks.** `uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest`.
- Migrations are append-only: never edit an applied `NNNN_*.sql`; add a new one.
