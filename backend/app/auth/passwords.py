"""Argon2id password hashing (D-007, SECURITY.md §4).

Parameters: m=65536 KiB (64 MiB), t=3, p=4, salt 16 B, hash 32 B — the
documented baseline; the encoded hash is stored in users.password_hash and
transparently upgraded on login when parameters change (needs_rehash).
Passwords and hashes are never logged.
"""

from __future__ import annotations

import contextlib

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from argon2.low_level import Type

MIN_PASSWORD_LEN = 12
MAX_PASSWORD_LEN = 1024

_hasher = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)

# Hash of a random throwaway string: unknown-username logins verify against it
# so response timing does not reveal whether the account exists (§10).
_DUMMY_HASH = _hasher.hash("dp-dummy-password-not-a-real-credential-7f3a9c1e")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> tuple[bool, bool]:
    """Return (valid, needs_rehash). Never raises on malformed input/hash."""
    try:
        _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False, False
    try:
        needs_rehash = _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        needs_rehash = True
    return True, needs_rehash


def dummy_verify(password: str) -> None:
    """Burn comparable time for unknown usernames (anti-enumeration)."""
    with contextlib.suppress(VerifyMismatchError, VerificationError, InvalidHashError):
        _hasher.verify(_DUMMY_HASH, password)


def password_policy_error(password: str) -> str | None:
    """SECURITY.md §4 policy: >= 12 chars, <= 1024, not empty/trivial."""
    if not isinstance(password, str) or not password or not password.strip():
        return "Password must not be empty"
    if len(password) < MIN_PASSWORD_LEN:
        return f"Password must be at least {MIN_PASSWORD_LEN} characters"
    if len(password) > MAX_PASSWORD_LEN:
        return f"Password must be at most {MAX_PASSWORD_LEN} characters"
    if len(set(password)) == 1:
        return "Password is too trivial"
    return None
