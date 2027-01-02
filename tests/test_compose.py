from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def test_database_logs_no_detail() -> None:
    """An error's DETAIL can quote a row's values into the server log."""
    text = (Path(__file__).parent.parent / "compose.yaml").read_text(encoding="utf-8")
    assert '"log_error_verbosity=terse"' in text


def test_the_bot_leaves_no_memory_dump() -> None:
    text = (Path(__file__).parent.parent / "compose.yaml").read_text(encoding="utf-8")
    bot = text[text.index("  bot:") : text.index("configs:\n  settings")]
    assert "ulimits: { core: 0 }" in bot


def test_no_command_leaves_a_memory_dump() -> None:
    """In a process of its own, because it can't be undone."""
    code = (
        "import ctypes, resource, sys\n"
        "from icearchive import cli\n"
        "try: cli.main(['check', '--config', '/nowhere'])\n"
        "except SystemExit: pass\n"
        "print(resource.getrlimit(resource.RLIMIT_CORE), ctypes.CDLL(None).prctl(3, 0, 0, 0, 0))\n"
    )
    out = subprocess.run(  # noqa: S603  (our own program)
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout
    assert out.splitlines()[-1] == "(0, 0) 0", out
