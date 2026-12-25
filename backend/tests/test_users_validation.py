"""Users Admin username validation unit tests (stage 5.3 audit finding 2)."""

from __future__ import annotations

import pytest

from app.auth.flows import AuthFlowError
from app.users.service import _validate_username


@pytest.mark.parametrize(
    "username",
    [
        "abc",  # minimum length 3
        "A" * 64,  # maximum length 64
        "user.name_1-x",
        "a.b-c_d0",
        "0_1",
    ],
)
def test_valid_usernames_accepted(username: str) -> None:
    assert _validate_username(username) == username


@pytest.mark.parametrize(
    "username",
    [
        "ab",  # too short
        "a" * 65,  # too long
        "abc\n",  # trailing LF ($ bug in match())
        "abc\r",  # trailing CR
        "ab\nc",  # internal LF
        "ab\rc",  # internal CR
        "ab\n",  # LF inside length-3 string
        "ab c",  # space
        "abc ",  # trailing space
        " abc",  # leading space
        "ab\tc",  # tab
        "ab/c",  # slash
        "ab@c",  # at-sign
        "абв",  # non-ASCII letters
        "",
    ],
)
def test_invalid_usernames_rejected(username: str) -> None:
    with pytest.raises(AuthFlowError) as exc:
        _validate_username(username)
    assert exc.value.status == 400
    assert exc.value.code == "validation_error"
    assert exc.value.details == {"field": "username"}
