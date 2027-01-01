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
M = "src/icearchive/store/migrations/0012_live_capture.sql"

# name: (file, what stands there once, what stands there instead)
BREAKS = {
    "deleted is stored again": (
        A,
        "if self._removed(msg.id):\n            self._settle",
        "if False:\n            self._settle",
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
        "if self._takes(channel_id, mid, snowflake_time(mid)) or stored:",
        "if stored:",
    ),
    "written while out is taken": (
        A,
        "if not admitted or self._written_while_out(",
        "if not admitted or False and self._written_while_out(",
    ),
    "no mark": (
        A,
        "if msg.edited_at is None or msg.author.is_bot or msg.author.webhook:",
        "if True:",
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
    "old words only hidden": (
        M,
        "    DELETE FROM message_revisions WHERE message_id = p_message_id;\n",
        "",
    ),
    "their files only hidden": (
        M,
        "    DELETE FROM attachments WHERE message_id = p_message_id;\n",
        "",
    ),
    "any news of a message counts as an edit": (
        A,
        "AND (edited_at IS NULL OR edited_at < %s) FOR UPDATE",
        "AND (edited_at IS NULL OR edited_at <= %s) FOR UPDATE",
    ),
    "a restore brings old words back": (
        C,
        "SELECT redact_words(message_id) FROM rights.withheld",
        "SELECT redact_words(message_id) FROM (SELECT 0::bigint AS message_id) AS none",
    ),
    "a restore forgets why words are gone": (
        C,
        "INSERT INTO rights.withheld SELECT message_id FROM messages m WHERE NOT EXISTS",
        "INSERT INTO rights.withheld SELECT message_id FROM messages m WHERE false AND NOT EXISTS",
    ),
    "a name while the words are redacted": (M, "SELECT (is_withheld(p_thread_id)", "SELECT (false"),
    "a name after the deletion": (
        A,
        "            self._hide_thread_name(message_id)\n        self",
        "        self",
    ),
    "a name after the erasure": (
        M,
        "AND c.kind = 'thread' AND is_nameless(",
        "AND false AND is_nameless(",
    ),
    "a name from before the return": (A, "if lifted.rowcount > 0:", "if False:"),
    "a list from before a hiding": (
        A,
        "late = hidings is not None and self._hidings(channel.id) > hidings",
        "late = False",
    ),
    "a wish leaves no note": (A, "            self._note_wish(msg)\n", ""),
    "a newer time is enough": (
        A,
        "differs = self._differs(msg, content_known)",
        "differs = self._differs(msg, content_known) is not None or None",
    ),
    "what nobody can see is taken for empty": (
        A,
        "if msg.is_blank and not content_known:\n            return None",
        "if False:\n            return None",
    ),
    "answers never lag": (
        A,
        "return None if read_at is None else read_at - self.answers_lag",
        "return read_at",
    ),
    "new messages off the list": (
        A,
        "            not row[4] or self._in_gap(",
        "            self._in_gap(",
    ),
    "deleted on request, and restored": (
        C,
        "JOIN messages USING (message_id) ORDER BY message_id",
        "JOIN messages USING (message_id) WHERE false",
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
