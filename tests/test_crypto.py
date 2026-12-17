from __future__ import annotations

import pytest

from icearchive.crypto import (
    CryptoError,
    author_hash,
    new_key,
    open_sealed,
    seal,
    unwrap_key,
    wrap_key,
)


def test_seal_round_trip() -> None:
    key = new_key()
    sealed = seal(key, b"hello archive", b"message:1:0")
    assert b"hello archive" not in sealed
    assert open_sealed(key, sealed, b"message:1:0") == b"hello archive"


def test_nonces_differ() -> None:
    key = new_key()
    assert seal(key, b"x", b"c") != seal(key, b"x", b"c")


def test_wrong_key_fails() -> None:
    sealed = seal(new_key(), b"secret", b"ctx")
    with pytest.raises(CryptoError):
        open_sealed(new_key(), sealed, b"ctx")


def test_wrong_context_fails() -> None:
    key = new_key()
    sealed = seal(key, b"secret", b"message:1:0")
    with pytest.raises(CryptoError):
        open_sealed(key, sealed, b"message:2:0")


def test_tampering_fails() -> None:
    key = new_key()
    sealed = bytearray(seal(key, b"secret", b"ctx"))
    sealed[-1] ^= 1
    with pytest.raises(CryptoError):
        open_sealed(key, bytes(sealed), b"ctx")


def test_destroyed_key_means_content_is_gone() -> None:
    kek, data_key = new_key(), new_key()
    wrapped = wrap_key(kek, data_key, "k1")
    sealed = seal(unwrap_key(kek, wrapped, "k1"), b"member words", b"message:1:0")
    wrapped_after_erasure = None
    with pytest.raises(CryptoError, match="destroyed"):
        unwrap_key(kek, wrapped_after_erasure, "k1")
    with pytest.raises(CryptoError, match="destroyed"):
        open_sealed(None, sealed, b"message:1:0")


def test_wrapped_key_bound_to_its_id() -> None:
    kek = new_key()
    wrapped = wrap_key(kek, new_key(), "k1")
    with pytest.raises(CryptoError):
        unwrap_key(kek, wrapped, "k2")


def test_bad_key_length() -> None:
    with pytest.raises(CryptoError):
        seal(b"short", b"x", b"c")


def test_unknown_version() -> None:
    with pytest.raises(CryptoError):
        open_sealed(new_key(), b"\x02" + bytes(40), b"c")


def test_author_hash_is_keyed_and_stable() -> None:
    pepper = b"p" * 32
    assert author_hash(pepper, 42) == author_hash(pepper, 42)
    assert author_hash(pepper, 42) != author_hash(pepper, 43)
    assert author_hash(pepper, 42) != author_hash(b"q" * 32, 42)
    assert len(author_hash(pepper, 42)) == 32
    with pytest.raises(CryptoError):
        author_hash(b"short", 42)
