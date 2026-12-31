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


GOOD = "ab/cd/abcd" + "0" * 60 + ".bin"


@pytest.mark.parametrize(
    "bad",
    [
        "../etc/passwd",
        "ab/cd/../x.bin",
        "ab/x.bin",
        "/ab/x.bin",
        "/etc/x.bin",
        "/ab/cd/x.bin",
        "ab/cd/x.txt",
        "ab/cd/" + "0" * 64 + ".bin",  # folders don't match the name
        GOOD.upper(),
        GOOD + "\n",
    ],
)
def test_paths_outside_refused(tmp_path: Path, bad: str) -> None:
    with pytest.raises(BlobError):
        BlobStore(tmp_path).get(bad)


def test_sweep_unreferenced_respects_grace_and_references(tmp_path: Path) -> None:
    import os
    import time
    from datetime import timedelta

    store = BlobStore(tmp_path)
    keep, _ = store.put(b"referenced")
    drop, _ = store.put(b"orphan")
    tmp = tmp_path / drop.rsplit("/", 1)[0] / "leftover.tmp123"
    tmp.write_bytes(b"half written")
    old = time.time() - 7200
    for p in (tmp_path / keep, tmp_path / drop, tmp):
        os.utime(p, (old, old))
    assert store.sweep_unreferenced({keep}, timedelta(hours=1)) == 2
    assert store.get(keep) == b"referenced"
    assert not (tmp_path / drop).exists()
    assert not tmp.exists()
