# Development

## Tools

| Tool | Use |
| --- | --- |
| [uv](https://docs.astral.sh/uv/) | Virtual environment and the locked dependencies (`uv.lock`) |
| Ruff | Lint (`ruff check`) and format (`ruff format`) |
| mypy | Strict type checks over `src/` and `tests/` |
| pytest | Unit tests; `-m pg` for PostgreSQL tests |

Python 3.12 or newer; the container uses 3.13.

## Checks

```bash
uv sync --all-extras
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

## PostgreSQL tests

`tests/test_store_pg.py` runs the migrations and the members'-rights functions against a real
PostgreSQL 17. It **drops the `keystore` schema and drops and recreates `public`** in the database
it's given, so point it only at a scratch database:

```bash
ICEARCHIVE_TEST_DSN=postgresql://icearchive:<scratch-password>@localhost:5432/icearchive_test \
  uv run pytest -m pg -v
```

`tests/test_store_model_pg.py` plays random steps against a model of what may be shown (`tests/store_model.py`), and
`tests/test_writer_pg.py` does the same with the writer in between. For more
than the usual 40 seeds set `ICEARCHIVE_SEEDS=1000`. After a change to the store or the model, see whether a scenario still
notices every rule that is broken on purpose (`tests/breaks.py`; it breaks a copy, not your files; more than an hour):

```bash
ICEARCHIVE_TEST_DSN=postgresql://icearchive:<scratch-password>@localhost:5432/icearchive_test \
  uv run python -m tests.breaks
```

Locally these run in the lab guest ([LAB.md](LAB.md)); on GitHub, CI starts a PostgreSQL service.

## Layout

```text
src/icearchive/
  cli.py            the `icearchive` command
  config.py         settings; secrets by reference
  crypto.py         per-author envelope encryption
  store/
    migrate.py      migration runner
    migrations/     NNNN_name.sql, append-only
tests/
config/             example settings
scripts/            standards tooling (lab.sh, pii-scan.mjs, repo-check.mjs), copied verbatim
```

## Migrations

Add `NNNN_name.sql` with the next number. Never edit one that has been applied anywhere: the runner
refuses a database whose recorded checksum differs from the file.

## CI

`.github/workflows/ci.yml` runs the checks on Python 3.13 and 3.12, the PostgreSQL tests, the
standards' checks (`repo-check`, `pii-scan`) and a container build. It runs once the repository is on
GitHub.
