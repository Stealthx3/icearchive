# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Phase 0 foundations: plan, decision log, vendored standards, AGPL-3.0 licence.
- Python project with uv, Ruff, mypy and pytest; CI workflow for GitHub.
- Raw store schema (migration 0001): messages with revisions, attachments, content-free redaction records,
  per-author keys, erasures, rights requests, retention and capture cursors; a checksummed migration runner.
- Per-author envelope encryption (AES-256-GCM, wrapped data keys, keyed hashes of member IDs).
- Settings file with secrets by reference only; `icearchive config check`, `db migrate`, `db status`, `check`.
- Dockerfile and Compose file for the bot and PostgreSQL 17.
- Owner checklists (Discord application, test server, developer duties) and a draft privacy policy.
