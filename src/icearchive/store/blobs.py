"""Sealed attachment files on the blob volume.

Files arrive already sealed with their author's key (``icearchive.crypto``); this module only stores
ciphertext. Each file is named by the SHA-256 of its ciphertext (``ab/cd/<64 hex>.bin``) and written
atomically (temporary file, then rename). Anything else is refused as a path.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from collections.abc import Iterator
from contextlib import suppress
from datetime import timedelta
from pathlib import Path

_BLOB = re.compile(r"([0-9a-f]{2})/([0-9a-f]{2})/([0-9a-f]{64})\.bin")


class BlobError(Exception):
    """A blob path was malformed or pointed outside the blob volume."""


class BlobStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _resolve(self, rel: str) -> Path:
        m = _BLOB.fullmatch(rel)
        if m is None or not m.group(3).startswith(m.group(1) + m.group(2)):
            raise BlobError("not a blob path")
        return self.root / m.group(1) / m.group(2) / f"{m.group(3)}.bin"

    def put(self, sealed: bytes) -> tuple[str, bytes]:
        """Store a sealed file; return its relative path and the SHA-256 of the ciphertext."""
        digest = hashlib.sha256(sealed).digest()
        hexd = digest.hex()
        rel = f"{hexd[:2]}/{hexd[2:4]}/{hexd}.bin"
        path = self._resolve(rel)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = path.with_name(f"{hexd}.tmp{os.getpid()}")
            with open(tmp, "wb") as fh:
                fh.write(sealed)
                fh.flush()
                os.fsync(fh.fileno())
            tmp.chmod(0o600)
            tmp.replace(path)
        return rel, digest

    def get(self, rel: str) -> bytes:
        return self._resolve(rel).read_bytes()

    def exists(self, rel: str) -> bool:
        return self._resolve(rel).is_file()

    def delete(self, rel: str) -> bool:
        """Remove a file; return whether it existed."""
        try:
            self._resolve(rel).unlink()
        except FileNotFoundError:
            return False
        return True

    def _old(self, grace: timedelta) -> Iterator[tuple[Path, str | None]]:
        """Files older than ``grace``, with their blob path, or None for a temporary file."""
        cutoff = time.time() - grace.total_seconds()
        if not self.root.exists():
            return
        for path in self.root.glob("*/*/*"):
            rel = path.relative_to(self.root).as_posix()
            blob = _BLOB.fullmatch(rel) is not None
            if not blob and ".tmp" not in path.name:
                continue
            with suppress(FileNotFoundError):
                if path.stat().st_mtime < cutoff:
                    yield path, rel if blob else None

    def unreferenced(self, referenced: set[str], grace: timedelta) -> bool:
        """Whether any blob file older than ``grace`` isn't in ``referenced``."""
        return any(rel is not None and rel not in referenced for _, rel in self._old(grace))

    def sweep_unreferenced(self, referenced: set[str], grace: timedelta) -> int:
        """Remove blob and temporary files no row references, once older than ``grace``."""
        removed = 0
        for path, rel in list(self._old(grace)):
            if rel is None or rel not in referenced:
                with suppress(FileNotFoundError):
                    path.unlink()
                    removed += 1
        return removed
