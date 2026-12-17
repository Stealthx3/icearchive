"""Envelope encryption for member content.

Each author has a 256-bit data key. Content is sealed with AES-256-GCM under that key; the data
key is stored only wrapped (sealed) by a key-encryption key (KEK) read from a secret file. The
database never sees a KEK or an unwrapped data key. Destroying the wrapped key makes everything
sealed under it unreadable, wherever copies of the ciphertext live (crypto-shredding).

Sealed format: ``version (1 byte) || nonce (12 bytes) || ciphertext || tag (16 bytes)``.
Associated data binds a ciphertext to where it belongs (for example ``b"message:123:0"``), so a
sealed value can't be moved to another row and still open.
"""

from __future__ import annotations

import hashlib
import hmac
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_BYTES = 32
_NONCE_BYTES = 12
_VERSION = b"\x01"


class CryptoError(Exception):
    """A value couldn't be opened: wrong key, wrong context, tampered, or a destroyed key."""


def new_key() -> bytes:
    """Return a fresh random 256-bit key."""
    return AESGCM.generate_key(bit_length=KEY_BYTES * 8)


def _check_key(key: bytes) -> None:
    if len(key) != KEY_BYTES:
        raise CryptoError(f"keys are {KEY_BYTES} bytes")


def seal(key: bytes, plaintext: bytes, context: bytes) -> bytes:
    """Encrypt ``plaintext`` under ``key``, bound to ``context``."""
    _check_key(key)
    nonce = os.urandom(_NONCE_BYTES)
    return _VERSION + nonce + AESGCM(key).encrypt(nonce, plaintext, _VERSION + context)


def open_sealed(key: bytes | None, sealed: bytes, context: bytes) -> bytes:
    """Decrypt a value from :func:`seal`. ``key=None`` stands for a destroyed key."""
    if key is None:
        raise CryptoError("the key was destroyed; this content is gone")
    _check_key(key)
    if len(sealed) < 1 + _NONCE_BYTES + 16 or sealed[:1] != _VERSION:
        raise CryptoError("not a sealed value of a known version")
    nonce, body = sealed[1 : 1 + _NONCE_BYTES], sealed[1 + _NONCE_BYTES :]
    try:
        return AESGCM(key).decrypt(nonce, body, _VERSION + context)
    except InvalidTag as exc:
        raise CryptoError("wrong key or context, or the value was changed") from exc


def wrap_key(kek: bytes, data_key: bytes, key_id: str) -> bytes:
    """Seal an author's data key under the KEK, bound to its key ID."""
    _check_key(data_key)
    return seal(kek, data_key, b"author-key:" + key_id.encode("ascii"))


def unwrap_key(kek: bytes, wrapped: bytes | None, key_id: str) -> bytes:
    """Open a wrapped data key. ``wrapped=None`` (a destroyed key) raises :class:`CryptoError`."""
    if wrapped is None:
        raise CryptoError("the key was destroyed; this content is gone")
    return open_sealed(kek, wrapped, b"author-key:" + key_id.encode("ascii"))


def author_hash(pepper: bytes, author_id: int) -> bytes:
    """Keyed hash of a Discord user ID, for records that must not hold the ID itself."""
    if len(pepper) < 16:
        raise CryptoError("the pepper must be at least 16 bytes")
    return hmac.new(pepper, b"author:" + str(author_id).encode("ascii"), hashlib.sha256).digest()
