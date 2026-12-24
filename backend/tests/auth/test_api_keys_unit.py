"""API key creation validation unit tests (D-046, stage 5.2 audit fixes).

Focus: name validation — ALL Unicode category Cc control characters (C0,
DEL, C1 including U+0085/U+009F), trimming, length boundaries and valid
Unicode text.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from app.auth.api_keys import API_KEY_NAME_MAX_LENGTH, _validate_create
from app.auth.flows import AuthFlowError
from app.auth.service import Principal

NOW = datetime.now(UTC)


def _principal(role: str = "user") -> Principal:
    return Principal(user_id=uuid.uuid4(), role=role, kind="jwt")


def _validate(name: str) -> tuple[str, list[str], datetime | None]:
    return _validate_create(_principal(), name, ["files:read"], None, NOW)


def test_control_characters_rejected_everywhere() -> None:
    controls = [
        "\x00",  # NUL (C0)
        "\x01",
        "\x08",
        "\x09",  # TAB
        "\x0a",  # LF
        "\x0d",  # CR
        "\x1f",  # last C0
        "\x7f",  # DEL
        "\x80",  # first C1
        "\x85",  # NEL (C1, also Unicode whitespace)
        "\x9f",  # last C1
    ]
    for char in controls:
        for name in (f"bad{char}name", f"{char}leading", f"trailing{char}", char):
            with pytest.raises(AuthFlowError) as exc:
                _validate(name)
            assert exc.value.status == 400, repr(name)
            assert exc.value.code == "validation_error"
            assert exc.value.details == {"field": "name"}


def test_valid_unicode_allowed_and_trim_preserved() -> None:
    text = "Ключ API — テスト 🔑 café e\u0301"
    cleaned, scopes, expires = _validate(text)
    assert cleaned == text
    assert scopes == ["files:read"]
    assert expires is None

    cleaned, _, _ = _validate("  spaced name  ")
    assert cleaned == "spaced name"


def test_name_length_boundaries_after_trim() -> None:
    max_name = "a" * API_KEY_NAME_MAX_LENGTH
    cleaned, _, _ = _validate(max_name)
    assert cleaned == max_name
    assert len(cleaned) == 100

    # Surrounding ordinary spaces are trimmed before the length check.
    cleaned, _, _ = _validate(f"  {max_name}  ")
    assert cleaned == max_name

    for bad in ("", "   ", "a" * (API_KEY_NAME_MAX_LENGTH + 1), f"  {'a' * 101}  "):
        with pytest.raises(AuthFlowError) as exc:
            _validate(bad)
        assert exc.value.status == 400
        assert exc.value.code == "validation_error"
        assert exc.value.details == {"field": "name"}


def test_non_string_name_rejected() -> None:
    with pytest.raises(AuthFlowError) as exc:
        _validate_create(_principal(), 123, ["files:read"], None, NOW)  # type: ignore[arg-type]
    assert exc.value.status == 400
