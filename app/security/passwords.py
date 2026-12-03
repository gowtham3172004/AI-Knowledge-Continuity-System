"""Password hashing (argon2id) and password policy."""
from __future__ import annotations

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.errors import ValidationFailed

_hasher = PasswordHasher()  # argon2id with library defaults (RFC 9106 low-memory profile)

_COMMON = {"password", "password1", "12345678", "123456789", "qwertyuiop", "letmein123",
           "welcome123", "admin12345", "iloveyou1"}


def validate_password_strength(password: str) -> None:
    problems = []
    if len(password) < 10:
        problems.append("at least 10 characters")
    if password.lower() in _COMMON or len(set(password)) < 4:
        problems.append("not a common/trivial password")
    if password.isalpha() or password.isdigit():
        problems.append("a mix of letters and digits or symbols")
    if len(password) > 256:
        problems.append("at most 256 characters")
    if problems:
        raise ValidationFailed("Password must be: " + "; ".join(problems))


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, hashed: str) -> bool:
    try:
        return _hasher.verify(hashed, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(hashed: str) -> bool:
    return _hasher.check_needs_rehash(hashed)


# Verified against when the e-mail is unknown, so login timing does not reveal account existence.
DUMMY_HASH = _hasher.hash("dummy-password-for-timing")
