"""Cryptographic and password helpers."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from datetime import UTC, datetime

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from cryptography.fernet import Fernet, InvalidToken

_PASSWORD_HASHER = PasswordHasher(time_cost=2, memory_cost=65536, parallelism=1)


def utcnow() -> datetime:
    return datetime.now(UTC)


def unix_time() -> float:
    return time.time()


def generate_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def csrf_token(nonce: str, app_key: str) -> str:
    message = b"csrf:" + nonce.encode("utf-8")
    return hmac.new(app_key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_csrf(token: str | None, nonce: str | None, app_key: str) -> bool:
    if not token or not nonce:
        return False
    expected = csrf_token(nonce, app_key)
    return hmac.compare_digest(token, expected)


def hash_password(password: str) -> str:
    return _PASSWORD_HASHER.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _PASSWORD_HASHER.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def encrypt_secret(value: str, app_key: str) -> str:
    return Fernet(app_key.encode("ascii")).encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_secret(value: str, app_key: str) -> str:
    try:
        return Fernet(app_key.encode("ascii")).decrypt(value.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Unable to decrypt secret") from exc
