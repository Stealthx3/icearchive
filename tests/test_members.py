"""How the operator's commands ask, on a real terminal."""

from __future__ import annotations

import getpass
import os
import pty
import subprocess
import sys
import warnings

import pytest

from icearchive import members

ID = "910000000000000101"


def test_the_terminal_does_not_show_the_id() -> None:
    """A container's terminal is its output, which Docker writes to a log on the host."""
    master, slave = pty.openpty()
    code = "from icearchive.members import _ask_id; print(len(_ask_id('Member: ')))"
    child = subprocess.Popen(  # noqa: S603  (our own code)
        [sys.executable, "-c", code],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    said = b""
    while b"Member: " not in said:
        said += os.read(master, 1024)
    os.write(master, ID.encode() + b"\n")
    try:
        while more := os.read(master, 1024):
            said += more
    except OSError:  # how Linux says that the other end is closed
        pass
    os.close(master)
    assert child.wait(10) == 0
    assert str(len(ID)).encode() in said
    assert ID.encode() not in said


def test_no_id_where_it_would_be_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    def shown(prompt: str) -> str:
        warnings.warn("Can not control echo on the terminal.", getpass.GetPassWarning, stacklevel=2)
        return ID

    monkeypatch.setattr("getpass.getpass", shown)
    with pytest.raises(members.StoppedError, match="would show"):
        members._ask_id("Member: ")
