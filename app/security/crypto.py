"""Symmetric encryption for stored secrets (database-connection passwords)."""
from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from app.config import Settings, get_settings
from app.core.errors import AppError


def _fernet(settings: Settings) -> Fernet:
    explicit = settings.CREDENTIAL_ENCRYPTION_KEY.get_secret_value()
    if explicit:
        return Fernet(explicit.encode())
    # Derive a stable key from SECRET_KEY so dev setups work; production should set an explicit key.
    digest = hashlib.sha256(
        b"aikcs-credential-key:" + settings.SECRET_KEY.get_secret_value().encode()
    ).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(plaintext: str, settings: Settings | None = None) -> str:
    return _fernet(settings or get_settings()).encrypt(plaintext.encode()).decode()


def decrypt_secret(token: str, settings: Settings | None = None) -> str:
    try:
        return _fernet(settings or get_settings()).decrypt(token.encode()).decode()
    except InvalidToken as e:
        raise AppError(
            "Stored credential cannot be decrypted (was the encryption key rotated?)"
        ) from e
