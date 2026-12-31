"""Which rules of the store does the model test notice when they are broken?

Run by hand, with a scratch database (see docs/DEVELOPMENT.md)::

    ICEARCHIVE_TEST_DSN=... uv run python -m tests.breaks [part of a name]

Each break is made in a copy of the source, never here. It ends with an error unless a **scenario**
notices every one: seeds find orders nobody thought of, but which rules they cover is chance.
``test_breaks`` makes sure that each break still fits the source.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parents[1]
A = "src/icearchive/store/archive.py"
C = "src/icearchive/store/checks.py"

# name: (file, what stands there once, what stands there instead)
BREAKS = {
    "deleted is stored again": (
        A,
        "if self._removed(msg.id):\n                self._settle",
        "if False:\n                self._settle",
    ),
    "no early deletion": (A, "            if not was_stored:\n", "            if False:\n"),
    "older over newer": (A, "or (row[1] is not None and msg.edited_at <= row[1])", ""),
    "refusal lifted by any page": (
        A,
        "= ANY(%s) AND refused_at < %s",
        "= ANY(%s) AND %s::timestamptz IS NOT NULL",
    ),
    "refusal never lifted": (
        A,
        "if message_ids and read_at is not None:",
        "if False and read_at is not None:",
    ),
    "refusal only if stored": (
        A,
        "if self._takes(channel_id, mid, snowflake_time(mid)) or mid in stored:",
        "if mid in stored:",
    ),
    "written while out is taken": (
        A,
        "or self._written_while_out(\n                msg.author.id, msg.created_at",
        "or False and self._written_while_out(\n                msg.author.id, msg.created_at",
    ),
    "no mark": (
        A,
        "if edited_at is not None and not (author.is_bot or author.webhook):",
        "if False:",
    ),
    "mark lifted by anything": (
        A,
        "return bool(row and row[0])\n\n    def _lift_mark",
        "return False\n\n    def _lift_mark",
    ),
    "mark never lifted": (
        A,
        "SELECT is_withheld(%s) AND NOT coalesce(",
        "SELECT is_withheld(%s) AND NOT false AND NOT coalesce(false AND ",
    ),
    "name kept by a mark": (A, "if new.rowcount > 0:", "if False:"),
    "files of hidden messages": (A, "row[0] is None or row[3]:", "row[0] is None:"),
    "removed files stay": (
        A,
        "key, payload, {a.id for a in msg.attachments})",
        "key, payload, None)",
    ),
    "restore hides nothing": (
        C,
        'CASE WHEN deleted_at IS NULL THEN now() END, now()"',
        'CASE WHEN deleted_at IS NULL THEN now() END, NULL::timestamptz"',
    ),
    "restore brings names back": (C, "AND c.name_hidings < h.hidings", "AND false"),
    "words taken in against a wish": (
        A,
        " OR EXISTS (SELECT 1 FROM rights.opt_outs WHERE author_hash = %s),",
        " OR (false AND EXISTS (SELECT 1 FROM rights.opt_outs WHERE author_hash = %s)),",
    ),
    "a name beside words nobody understands": (
        A,
        "AND NOT c.name_hidden AND NOT is_hidden(c.channel_id)",
        "AND NOT c.name_hidden",
    ),
    "a restored name before its check": (
        A,
        '" AND NOT is_unchecked(c.channel_id) WHERE c.channel_id = %s"',
        '" WHERE c.channel_id = %s"',
    ),
    "a name hidden for ever": (
        A,
        "name_hidden = c.name_hidden AND NOT %s",
        "name_hidden = c.name_hidden AND (NOT %s OR true)",
    ),
}


def broken(name: str) -> str:
    """The file with that break in it."""
    file, old, new = BREAKS[name]
    good = (ROOT / file).read_text(encoding="utf-8")
    if good.count(old) != 1:
        raise ValueError(f"{name!r} no longer fits {file}: found {good.count(old)} times")
    return good.replace(old, new)


def noticed(name: str) -> tuple[int, list[str]]:
    """How many seeds fail with that break, and which scenarios."""
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder)
        for part in ("src", "tests"):
            shutil.copytree(ROOT / part, copy / part)
        shutil.copy(ROOT / "pyproject.toml", copy)
        (copy / BREAKS[name][0]).write_text(broken(name), encoding="utf-8")
        env = {**os.environ, "PYTHONPATH": str(copy / "src"), "ICEARCHIVE_SHORTEN_SECONDS": "0"}
        run = [sys.executable, "-m", "pytest", "-q", "--tb=line", "-p", "no:cacheprovider"]
        out = subprocess.run(  # noqa: S603  (our own tests)
            [*run, "tests/test_store_model_pg.py"],
            cwd=copy,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        ).stdout
    if " passed" not in out:
        raise RuntimeError(f"the tests didn't run:\n{out[-2000:]}")
    failed = re.findall(r"^(?:FAILED|ERROR) \S+?::(\S+)", out, re.M)
    scenarios = [f for f in failed if not f.startswith(("test_random_steps", "test_the_seeds"))]
    return sum(f.startswith("test_random_steps") for f in failed), scenarios


def main() -> None:
    if not os.environ.get("ICEARCHIVE_TEST_DSN"):
        sys.exit("set ICEARCHIVE_TEST_DSN to a scratch database")
    missed = []
    for name in (n for n in BREAKS if " ".join(sys.argv[1:]) in n):
        seeds, scenarios = noticed(name)
        print(f"{name}: {seeds} seeds; {', '.join(scenarios) or 'NO SCENARIO'}", flush=True)
        if not scenarios:
            missed.append(name)
    if missed:
        sys.exit(f"no scenario notices: {', '.join(missed)}")


if __name__ == "__main__":
    main()
