"""Field encryption and keyed lookup hashes for stored KYC identifiers."""

import hashlib
import hmac
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import Settings, settings

_VERSION = b"\x01"
_NONCE_BYTES = 12


class KycCryptoConfigurationError(RuntimeError):
    """KYC_ENCRYPTION_KEY is missing or malformed."""


class KycCrypto:
    """AES-256-GCM for values, HMAC-SHA256 for equality lookups.

    Two subkeys are derived from KYC_ENCRYPTION_KEY so the lookup hash
    reveals nothing about the ciphertext key.
    """

    def __init__(self, config: Settings | None = None) -> None:
        config = config if config is not None else settings
        raw = config.KYC_ENCRYPTION_KEY.get_secret_value().strip().lower()
        if len(raw) != 64 or any(c not in "0123456789abcdef" for c in raw):
            raise KycCryptoConfigurationError("KYC encryption is not configured")
        master = bytes.fromhex(raw)
        self._aead = AESGCM(hmac.new(master, b"kyc-encryption-v1", hashlib.sha256).digest())
        self._lookup_key = hmac.new(master, b"kyc-lookup-v1", hashlib.sha256).digest()

    def encrypt(self, value: str, *, context: str) -> bytes:
        nonce = os.urandom(_NONCE_BYTES)
        sealed = self._aead.encrypt(nonce, value.encode("utf-8"), context.encode("utf-8"))
        return _VERSION + nonce + sealed

    def decrypt(self, blob: bytes, *, context: str) -> str:
        if not blob or blob[:1] != _VERSION:
            raise ValueError("Unsupported ciphertext")
        nonce = blob[1 : 1 + _NONCE_BYTES]
        try:
            plain = self._aead.decrypt(nonce, blob[1 + _NONCE_BYTES :], context.encode("utf-8"))
        except InvalidTag:
            raise ValueError("Ciphertext failed authentication") from None
        return plain.decode("utf-8")

    def lookup_hash(self, value: str, *, context: str) -> str:
        message = f"{context}:{value}".encode("utf-8")
        return hmac.new(self._lookup_key, message, hashlib.sha256).hexdigest()
