"""Fernet encryption for values stored in the database (access tokens, TOTP secrets)."""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken

from app.config import ConfigError, Settings


class DecryptionError(Exception):
    """Stored ciphertext could not be decrypted (wrong or rotated TOKEN_ENCRYPTION_KEY)."""


def _fernet(settings: Settings) -> Fernet:
    if settings.token_encryption_key is None:
        raise ConfigError("missing required setting(s): TOKEN_ENCRYPTION_KEY")
    return Fernet(settings.token_encryption_key.reveal().encode())


def encrypt(settings: Settings, plaintext: str) -> str:
    """Encrypt ``plaintext`` with TOKEN_ENCRYPTION_KEY; returns a text token."""
    return _fernet(settings).encrypt(plaintext.encode()).decode()


def decrypt(settings: Settings, token: str) -> str:
    """Decrypt a value produced by :func:`encrypt`."""
    try:
        return _fernet(settings).decrypt(token.encode()).decode()
    except InvalidToken:  # do not chain: the message must not echo data
        raise DecryptionError("stored value could not be decrypted") from None
