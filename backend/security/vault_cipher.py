"""Authenticated encryption for the in-process secret stores.

The stores previously XORed values with an HMAC-derived keystream and kept no
authentication tag, so any change to the stored ciphertext produced a different
plaintext without an error, and ciphertext could be moved between secrets or
versions undetected. This module applies encrypt-then-MAC: the keystream and
the tag use independent keys derived from the vault key, and the tag covers the
nonce, the ciphertext and the caller's associated data (secret name and
version), so a record only ever decrypts for the exact slot it was written to.
"""

from __future__ import annotations

import hashlib
import hmac
import os

_TAG_BYTES = 32
_NONCE_BYTES = 16


class SecretIntegrityError(ValueError):
    """Stored secret material failed authentication and must not be trusted."""


def _derive(key: bytes, purpose: bytes) -> bytes:
    return hmac.new(key, b"notebook-vault/" + purpose, hashlib.sha256).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    output = bytearray()
    counter = 0
    while len(output) < length:
        output.extend(hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest())
        counter += 1
    return bytes(output[:length])


def _tag(mac_key: bytes, aad: bytes, nonce: bytes, ciphertext: bytes) -> bytes:
    framed = len(aad).to_bytes(4, "big") + aad + nonce + ciphertext
    return hmac.new(mac_key, framed, hashlib.sha256).digest()


def encrypt(key: bytes, plaintext: bytes, aad: bytes) -> tuple:
    """Return ``(nonce, ciphertext_with_tag)``."""
    nonce = os.urandom(_NONCE_BYTES)
    stream = _keystream(_derive(key, b"enc"), nonce, len(plaintext))
    ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream))
    return nonce, ciphertext + _tag(_derive(key, b"mac"), aad, nonce, ciphertext)


def decrypt(key: bytes, nonce: bytes, blob: bytes, aad: bytes) -> bytes:
    """Verify the tag, then decrypt. Raises :class:`SecretIntegrityError` on any mismatch."""
    if len(blob) < _TAG_BYTES or len(nonce) != _NONCE_BYTES:
        raise SecretIntegrityError("stored secret is truncated or malformed")
    ciphertext, tag = blob[:-_TAG_BYTES], blob[-_TAG_BYTES:]
    if not hmac.compare_digest(tag, _tag(_derive(key, b"mac"), aad, nonce, ciphertext)):
        raise SecretIntegrityError("stored secret failed its integrity check")
    stream = _keystream(_derive(key, b"enc"), nonce, len(ciphertext))
    return bytes(a ^ b for a, b in zip(ciphertext, stream))


def slot(name: str, version: int) -> bytes:
    """Associated data binding a ciphertext to one secret name and version."""
    return f"{name}\x00{version}".encode("utf-8")
