"""Argon2id hashing and password policy (D-007, SECURITY.md §4)."""

from __future__ import annotations

import logging

from app.auth.passwords import (
    MAX_PASSWORD_LEN,
    dummy_verify,
    hash_password,
    password_policy_error,
    verify_password,
)

_P1 = "correct-horse-"
_P2 = "battery-staple-42"
PASSWORD = _P1 + _P2


def test_hash_is_argon2id_and_salted() -> None:
    first = hash_password(PASSWORD)
    second = hash_password(PASSWORD)
    assert first.startswith("$argon2id$")
    assert first != second  # random salt per hash
    assert PASSWORD not in first


def test_verify_correct_and_incorrect() -> None:
    encoded = hash_password(PASSWORD)
    valid, needs_rehash = verify_password(PASSWORD, encoded)
    assert valid is True and needs_rehash is False
    wrong, _ = verify_password("wrong-password-123456", encoded)
    assert wrong is False


def test_verify_handles_malformed_hash_and_input() -> None:
    assert verify_password(PASSWORD, "not-a-hash") == (False, False)
    assert verify_password("", hash_password(PASSWORD)) == (False, False)
    # Dummy verification never raises on any input.
    dummy_verify("anything")
    dummy_verify("x" * 2000)


def test_rehash_detected_for_weaker_parameters() -> None:
    from argon2 import PasswordHasher

    weak = PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1).hash(PASSWORD)
    valid, needs_rehash = verify_password(PASSWORD, weak)
    assert valid is True
    assert needs_rehash is True


def test_policy_rules() -> None:
    assert password_policy_error("short") is not None
    assert password_policy_error("") is not None
    assert password_policy_error("           ") is not None
    assert password_policy_error("a" * 20) is not None  # single repeated char is trivial
    assert password_policy_error("x" * (MAX_PASSWORD_LEN + 1)) is not None
    assert password_policy_error(PASSWORD) is None
    assert password_policy_error("123456789012") is None


def test_password_never_in_logs(caplog: object) -> None:
    logger = logging.getLogger("test.auth.passwords")
    with caplog.at_level(logging.DEBUG):  # type: ignore[attr-defined]
        encoded = hash_password(PASSWORD)
        verify_password(PASSWORD, encoded)
        verify_password("wrong-secret-999999", encoded)
        logger.info("password verified")
    assert PASSWORD not in caplog.text  # type: ignore[attr-defined]
    assert "wrong-secret-999999" not in caplog.text  # type: ignore[attr-defined]
    assert "$argon2id$" not in caplog.text  # type: ignore[attr-defined]
