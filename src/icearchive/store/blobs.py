"""Sealed attachment files on the blob volume.

Files arrive already sealed with their author's key (``icearchive.crypto``); this module only stores
ciphertext. Each file is named by the SHA-256 of its ciphertext and written atomically (temporary
file, then rename), two directory levels deep so no folder grows too large.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath


class BlobError(Exception):
    """A blob path was malformed or pointed outside the blob volume."""


class BlobStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _resolve(self, rel: str) -> Path:
        parts = PurePosixPath(rel).parts
        if (
            len(parts) != 3
            or any(p in ("", ".", "..") for p in parts)
            or not parts[2].endswith(".bin")
        ):
            raise BlobError(f"not a blob path: {rel!r}")
        return self.root.joinpath(*parts)

    def put(self, sealed: bytes) -> tuple[str, bytes]:
        """Store a sealed file; return its relative path and the SHA-256 of the ciphertext."""
        digest = hashlib.sha256(sealed).digest()
        hexd = digest.hex()
        rel = f"{hexd[:2]}/{hexd[2:4]}/{hexd}.bin"
        path = self._resolve(rel)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = path.with_suffix(f".tmp{os.getpid()}")
            with open(tmp, "wb") as fh:
                fh.write(sealed)
                fh.flush()
                os.fsync(fh.fileno())
            tmp.chmod(0o600)
            tmp.replace(path)
        return rel, digest

    def get(self, rel: str) -> bytes:
        return self._resolve(rel).read_bytes()

    def delete(self, rel: str) -> bool:
        """Remove a file; return whether it existed. Empty folders are left for a later sweep."""
        try:
            self._resolve(rel).unlink()
        except FileNotFoundError:
            return False
        return True
