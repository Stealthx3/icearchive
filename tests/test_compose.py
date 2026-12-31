from __future__ import annotations

from pathlib import Path


def test_database_logs_no_detail() -> None:
    """An error's DETAIL can quote a row's values into the server log."""
    text = (Path(__file__).parent.parent / "compose.yaml").read_text(encoding="utf-8")
    assert '"log_error_verbosity=terse"' in text
