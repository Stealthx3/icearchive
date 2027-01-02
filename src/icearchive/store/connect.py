"""A connection that can't hang for long.

Without limits of its own, a client waits for ever for a server that is gone without a word. What
the server limits itself is set by :class:`icearchive.store.archive.Archive` on every connection:
``transaction_timeout`` ends any write or query, a single statement too.

One case is left: a server that is there and answers nothing, because it is frozen. Only whoever
waits knows for how long it may (``Writer`` cuts its connection then).
"""

from __future__ import annotations

from typing import Any

import psycopg

LIMITS: dict[str, Any] = {  # assumptions
    "connect_timeout": 5,  # seconds, until the server has let us in
    "tcp_user_timeout": 30_000,  # milliseconds, until what we sent must have arrived
    "keepalives": 1,  # asks whether the other machine is still there, while we wait for an answer
    "keepalives_idle": 15,
    "keepalives_interval": 5,
    "keepalives_count": 3,
}


def connect(conninfo: str) -> psycopg.Connection[tuple[Any, ...]]:
    return psycopg.connect(conninfo, **LIMITS)
