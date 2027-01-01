"""The breaks for the model test still fit the source: see ``breaks``."""

from __future__ import annotations

import pytest

from tests.breaks import BREAKS, broken


@pytest.mark.parametrize("name", BREAKS)
def test_the_break_fits(name: str) -> None:
    assert broken(name)
