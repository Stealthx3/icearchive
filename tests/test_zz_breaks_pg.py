"""For one CI run: which rules of the store does the model notice when they are broken?"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.pg, pytest.mark.skipif("ICEARCHIVE_TEST_DSN" not in __import__("os").environ, reason="no database")]

A = "src/icearchive/store/archive.py"
C = "src/icearchive/store/checks.py"
M = "src/icearchive/store/migrations/0010_marks_and_restores.sql"
BREAKS = {
    "deleted is stored again": (A, "if self._removed(msg.id):\n                self._settle", "if False:\n                self._settle"),
    "no early deletion": (A, "            if not was_stored:\n", "            if False:\n"),
    "older over newer": (A, "or (row[1] is not None and msg.edited_at <= row[1])", ""),
    "refusal lifted by any page": (A, "= ANY(%s) AND refused_at < %s", "= ANY(%s) AND %s::timestamptz IS NOT NULL"),
    "refusal never lifted": (A, "if message_ids and read_at is not None:", "if False and read_at is not None:"),
    "refusal only if stored": (A, "if self._takes(channel_id, mid, snowflake_time(mid)) or mid in stored:", "if mid in stored:"),
    "written while out is taken": (A, "or self._written_while_out(\n                msg.author.id, msg.created_at", "or False and self._written_while_out(\n                msg.author.id, msg.created_at"),
    "no mark": (A, "if edited_at is not None and not (author.is_bot or author.webhook):", "if False:"),
    "mark lifted by anything": (A, "return bool(row and row[0])\n\n    def _lift_mark", "return False\n\n    def _lift_mark"),
    "mark never lifted": (A, "SELECT is_withheld(%s) AND NOT coalesce(", "SELECT is_withheld(%s) AND NOT false AND NOT coalesce(false AND "),
    "name kept by a mark": (A, "if new.rowcount > 0:", "if False:"),
    "files of hidden messages": (A, "row[0] is None or row[3]:", "row[0] is None:"),
    "removed files stay": (A, "key, payload, {a.id for a in msg.attachments})", "key, payload, None)"),
    "restore hides nothing": (C, "CASE WHEN deleted_at IS NULL THEN now() END, now()\"", "CASE WHEN deleted_at IS NULL THEN now() END, NULL::timestamptz\""),
    "restore brings names back": (C, "AND c.name_hidings < h.hidings", "AND false"),
}


def test_breaks() -> None:
    said = []
    for name, (file, old, new) in BREAKS.items():
        path = Path(file)
        good = path.read_text()
        if good.count(old) != 1:
            said.append(f"{name}: NOT APPLIED {good.count(old)}")
            continue
        path.write_text(good.replace(old, new))
        try:
            out = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider", "tests/test_store_model_pg.py"],
                capture_output=True, text=True, check=False,
            ).stdout
        finally:
            path.write_text(good)
        story = out.split("What happened, in order:")
        if len(story) > 1:
            for line in (story[0].splitlines()[-2:] + story[1].splitlines())[:26]:
                print("STORY", name, "|", line[:150])
        failed = re.findall(r"^(?:FAILED|ERROR) \S+::(\S+)(?: - (.{0,60}))?", out, re.M)
        seeds = [f for f in failed if "random_steps" in f[0]]
        rest = [f[0] for f in failed if "random_steps" not in f[0]]
        said.append(f"{name}: seeds {len(seeds)}, {rest}, {seeds[0][1] if seeds else ''}")
    for line in said:
        print("BREAK", line)
    raise AssertionError("see the output")
