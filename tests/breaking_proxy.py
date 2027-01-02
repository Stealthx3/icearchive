"""A TCP proxy in front of PostgreSQL that cuts the connection around a COMMIT.

* ``cut = "after"``: the COMMIT reaches the server, the server confirms it, and the connection dies
  before the client hears of it. The write happened; the client can't know.
* ``cut = "before"``: the connection dies with the COMMIT on its way. The write didn't happen; the
  client sees the same error.

``frozen``: it takes everything and passes nothing on, like a server that hangs. Nobody hears of it.
"""

from __future__ import annotations

import socket
import threading
from contextlib import suppress
from typing import Any

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo


class BreakingProxy:
    def __init__(self, dsn: str) -> None:
        self._info: dict[str, Any] = conninfo_to_dict(dsn)
        host, port = self._info.get("host") or "localhost", self._info.get("port") or 5432
        self._upstream = (str(host), int(port))
        self._server = socket.create_server(("127.0.0.1", 0))
        self.cut: str | None = None
        self.skip = 0  # commits to let through first
        self.frozen = False
        self.took = threading.Event()  # something, while it was frozen
        self.server_confirmed = threading.Event()
        self._waiting = False
        self._open: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def connect(self) -> psycopg.Connection[tuple[Any, ...]]:
        port = self._server.getsockname()[1]
        info = {**self._info, "host": "127.0.0.1", "port": port}
        # In clear, so the proxy can see the COMMIT.
        return psycopg.connect(make_conninfo(**info, sslmode="disable", gssencmode="disable"))

    def close(self) -> None:
        """And hang up, or a thread that waits for an answer would keep the program from ending."""
        self._server.close()
        for s in self._open:
            with suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            server = socket.create_connection(self._upstream)
            self._open += [client, server]
            for fn in (self._to_server, self._to_client):
                threading.Thread(target=fn, args=(client, server), daemon=True).start()

    @staticmethod
    def _hang_up(*socks: socket.socket) -> None:
        for s in socks:
            with suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)
            s.close()

    def _to_server(self, client: socket.socket, server: socket.socket) -> None:
        try:
            while data := client.recv(65536):
                if self.frozen:
                    self.took.set()
                    continue
                if self.cut and b"COMMIT" in data and self.skip:
                    self.skip -= 1
                elif self.cut and b"COMMIT" in data:
                    if self.cut == "before":
                        break
                    self._waiting = True
                server.sendall(data)
        except OSError:
            pass
        self._hang_up(client, server)

    def _to_client(self, client: socket.socket, server: socket.socket) -> None:
        try:
            while data := server.recv(65536):
                if self._waiting and b"COMMIT\x00" in data:  # the server's "command complete"
                    self.server_confirmed.set()
                    break
                client.sendall(data)
        except OSError:
            pass
        self._hang_up(client, server)
