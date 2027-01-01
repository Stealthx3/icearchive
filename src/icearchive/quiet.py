"""No copy of this process's memory on a disk: it holds what members wrote, and the keys."""

from __future__ import annotations

import ctypes
import resource
import sys
from contextlib import suppress

_PR_SET_DUMPABLE = 4


def no_memory_dumps() -> None:
    """The limit alone isn't enough: a handler the host set up can ignore it (``core_pattern`` with
    a pipe). A process that isn't dumpable gets none either way."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform == "linux":
        with suppress(OSError, AttributeError):
            ctypes.CDLL(None).prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0)
