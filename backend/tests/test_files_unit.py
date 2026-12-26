from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from app.files.service import (
    FilesError,
    _content_disposition,
    _decode_cursor,
    _encode_cursor,
    _escape_like,
    _if_none_match,
    _normalize_sort,
    _parse_range,
    _validate_limit,
)


@pytest.mark.parametrize(
    ("header", "size", "expected"),
    [
        ("bytes=0-3", 10, (0, 3)),
        ("bytes=4-", 10, (4, 9)),
        ("bytes=-3", 10, (7, 9)),
        ("bytes=0-999", 10, (0, 9)),
        ("bytes=-999", 10, (0, 9)),
        ("bytes=9-9", 10, (9, 9)),
    ],
)
def test_parse_range_valid(header: str, size: int, expected: tuple[int, int]) -> None:
    assert _parse_range(header, size) == expected


@pytest.mark.parametrize(
    ("header", "size"),
    [
        ("bytes=0-1,2-3", 10),
        ("items=0-1", 10),
        ("bytes=", 10),
        ("bytes=-", 10),
        ("bytes=-0", 10),
        ("bytes=10-", 10),
        ("bytes=5-2", 10),
        ("bytes=a-b", 10),
        ("bytes=0-1", 0),
        ("bytes=-1", 0),
    ],
)
def test_parse_range_invalid(header: str, size: int) -> None:
    with pytest.raises(FilesError) as exc:
        _parse_range(header, size)
    assert exc.value.status == 416
    assert exc.value.code == "range_not_satisfiable"
    assert exc.value.details == {"size": size}
    assert exc.value.headers["Content-Range"] == f"bytes */{size}"


def test_if_none_match_and_disposition() -> None:
    etag = '"' + "a" * 64 + '"'
    assert _if_none_match(etag, etag)
    assert _if_none_match(f"W/{etag}", etag)
    assert _if_none_match("*", etag)
    assert _if_none_match(f'"other", {etag}', etag)
    assert not _if_none_match('"other"', etag)
    assert not _if_none_match(None, etag)

    header = _content_disposition('отчёт "x"\n.pdf')
    assert header.startswith('attachment; filename="')
    assert "\n" not in header and "\r" not in header
    assert "filename*=UTF-8''" in header
    assert "report.pdf" in _content_disposition("report.pdf")


def test_validation_helpers() -> None:
    assert _normalize_sort(None) == ("created_at", True, "-created_at")
    assert _normalize_sort("name") == ("name", False, "name")
    with pytest.raises(FilesError) as exc:
        _normalize_sort("password")
    assert exc.value.status == 400 and exc.value.details == {"field": "sort"}
    assert _validate_limit(None) == 50
    assert _validate_limit("200") == 200
    for bad in ("0", "201", "abc", "", "-1", True):
        with pytest.raises(FilesError) as exc2:
            _validate_limit(bad)  # type: ignore[arg-type]
        assert exc2.value.status == 400
    assert _escape_like("100%_a\\b") == "100\\%\\_a\\\\b"


def test_cursor_roundtrip_and_scope_validation() -> None:
    file_id = uuid.uuid4()
    scope = "scope-a"
    value = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    token = _encode_cursor("-created_at", value.isoformat(), file_id, scope)
    decoded, decoded_id = _decode_cursor(
        token, sort_spec="-created_at", scope=scope, field="created_at"
    )
    assert decoded == value and decoded_id == file_id
    with pytest.raises(FilesError):
        _decode_cursor(token, sort_spec="-updated_at", scope=scope, field="updated_at")
    with pytest.raises(FilesError):
        _decode_cursor(token, sort_spec="-created_at", scope="scope-b", field="created_at")
    with pytest.raises(FilesError):
        _decode_cursor("not-base64!!!", sort_spec="-created_at", scope=scope, field="created_at")
