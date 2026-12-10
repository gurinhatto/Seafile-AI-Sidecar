"""Token encryption at rest (Fernet) and token fingerprints.

The key comes from MEMORIES_SECRET_KEY. Generate one with:
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
"""

from __future__ import annotations

import hashlib

from cryptography.fernet import Fernet, InvalidToken

from .config import get_settings

_fernet: Fernet | None = None


class MissingSecretKey(RuntimeError):
    pass


def _get() -> Fernet:
    global _fernet
    if _fernet is None:
        key = get_settings().secret_key
        if not key:
            raise MissingSecretKey("MEMORIES_SECRET_KEY is not set")
        _fernet = Fernet(key.encode())
    return _fernet


def reset() -> None:
    global _fernet
    _fernet = None


def encrypt_token(token: str) -> bytes:
    return _get().encrypt(token.encode())


def decrypt_token(blob: bytes) -> str | None:
    try:
        return _get().decrypt(blob).decode()
    except InvalidToken:
        return None


def token_fingerprint(token: str) -> str:
    """Stable, non-reversible id for a token. Safe to keep in memory and the DB."""
    return hashlib.sha256(token.encode()).hexdigest()
