from __future__ import annotations

from pathlib import Path

import pytest

from icearchive.store.blobs import BlobError, BlobStore


def test_put_get_delete(tmp_path: Path) -> None:
    store = BlobStore(tmp_path)
    rel, digest = store.put(b"sealed bytes")
    assert len(digest) == 32
    assert rel.endswith(f"{digest.hex()}.bin")
    assert store.get(rel) == b"sealed bytes"
    assert (tmp_path / rel).stat().st_mode & 0o777 == 0o600
    assert store.delete(rel) is True
    assert store.delete(rel) is False


def test_same_content_same_path(tmp_path: Path) -> None:
    store = BlobStore(tmp_path)
    assert store.put(b"x")[0] == store.put(b"x")[0]


@pytest.mark.parametrize(
    "bad", ["../etc/passwd", "ab/cd/../x.bin", "ab/x.bin", "ab/cd/x.txt", "/ab/cd/x.bin"]
)
def test_paths_outside_refused(tmp_path: Path, bad: str) -> None:
    with pytest.raises(BlobError):
        BlobStore(tmp_path).get(bad)
