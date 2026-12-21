from __future__ import annotations

from argon2 import PasswordHasher, Type

from app.core.passwords import hash_password, needs_rehash, verify_password


def test_hash_is_argon2id_with_d007_parameters() -> None:
    encoded = hash_password("correct horse battery staple")
    assert encoded.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
    hasher = PasswordHasher()
    params = hasher.check_needs_rehash(encoded)
    assert params is False


def test_verify_correct_and_wrong_password() -> None:
    encoded = hash_password("s3cret-password")
    assert verify_password(encoded, "s3cret-password") is True
    assert verify_password(encoded, "wrong-password") is False


def test_hash_is_salted_unique() -> None:
    assert hash_password("same") != hash_password("same")


def test_needs_rehash_for_weaker_parameters() -> None:
    weak = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1, type=Type.ID).hash("x")
    assert needs_rehash(weak) is True


def test_plaintext_not_in_hash() -> None:
    password = "plaintext-must-not-appear"
    assert password not in hash_password(password)
