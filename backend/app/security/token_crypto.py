"""Authenticated encryption for third-party credentials stored in the database.

AES-256-GCM (via the `cryptography` package). Every value gets a fresh
random 96-bit nonce, and a caller-supplied `context` is bound in as
associated data (AAD): a ciphertext only decrypts for the exact context it
was encrypted with, so a stored token cannot be copied onto another
connector/workspace row and still decrypt. Any failure - wrong key,
tampering, wrong context, malformed input - raises the same generic
CredentialCryptoError; it never includes key material, plaintext or
ciphertext.

Stored format: urlsafe-base64( 0x01 || nonce(12) || ciphertext+tag ).
The leading version byte allows a future key/algorithm rotation.
"""

import base64
import binascii
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_VERSION = b"\x01"
_NONCE_BYTES = 12
_KEY_BYTES = 32


class CredentialCryptoError(Exception):
    """Encryption or decryption failed. The message is deliberately generic."""


def _b64decode(value: str) -> bytes:
    padded = value.strip() + "=" * (-len(value.strip()) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError):
        raise CredentialCryptoError("Invalid encoded value") from None


class TokenCipher:
    def __init__(self, key: bytes):
        if len(key) != _KEY_BYTES:
            raise CredentialCryptoError("Invalid encryption key")
        self._aead = AESGCM(key)

    @classmethod
    def from_encoded(cls, encoded_key: str) -> "TokenCipher":
        """Build a cipher from URL-safe base64 of a 32-byte key."""
        try:
            key = _b64decode(encoded_key)
        except CredentialCryptoError:
            raise CredentialCryptoError("Invalid encryption key") from None
        return cls(key)

    @staticmethod
    def generate_key() -> str:
        """A fresh random key, for operators (see the setup instructions)."""
        return base64.urlsafe_b64encode(os.urandom(_KEY_BYTES)).decode("ascii")

    def encrypt(self, plaintext: str, *, context: str) -> str:
        nonce = os.urandom(_NONCE_BYTES)
        try:
            sealed = self._aead.encrypt(nonce, plaintext.encode("utf-8"), context.encode("utf-8"))
        except Exception:
            raise CredentialCryptoError("Encryption failed") from None
        return base64.urlsafe_b64encode(_VERSION + nonce + sealed).decode("ascii")

    def decrypt(self, token: str, *, context: str) -> str:
        raw = _b64decode(token)
        if len(raw) < 1 + _NONCE_BYTES + 16 or raw[:1] != _VERSION:
            raise CredentialCryptoError("Unable to decrypt credential")
        nonce, sealed = raw[1 : 1 + _NONCE_BYTES], raw[1 + _NONCE_BYTES :]
        try:
            return self._aead.decrypt(nonce, sealed, context.encode("utf-8")).decode("utf-8")
        except (InvalidTag, UnicodeDecodeError, ValueError):
            raise CredentialCryptoError("Unable to decrypt credential") from None
