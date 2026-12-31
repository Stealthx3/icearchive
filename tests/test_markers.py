from __future__ import annotations

from pathlib import Path


def test_every_postgresql_test_file_is_marked() -> None:
    """Without the marker CI leaves the file out, and is green all the same."""
    unmarked = [
        path.name
        for path in Path(__file__).parent.glob("test_*_pg.py")
        if "\npytestmark = pytest.mark.pg\n" not in path.read_text(encoding="utf-8")
    ]
    assert unmarked == []
