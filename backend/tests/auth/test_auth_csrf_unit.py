"""CSRF Origin/Referer checks on FULL normalized origins (D-045, SECURITY §12)."""

from __future__ import annotations

from types import SimpleNamespace

from app.auth.router import _normalize_origin, _origin_allowed


def _request(headers: dict[str, str], scheme: str = "http") -> object:
    lowered = {k.lower(): v for k, v in headers.items()}
    return SimpleNamespace(headers=lowered, url=SimpleNamespace(scheme=scheme))


def _req(
    host: str = "testserver",
    *,
    origin: str | None = None,
    referer: str | None = None,
    forwarded_proto: str | None = None,
) -> object:
    headers: dict[str, str] = {"host": host}
    if origin is not None:
        headers["origin"] = origin
    if referer is not None:
        headers["referer"] = referer
    if forwarded_proto is not None:
        headers["x-forwarded-proto"] = forwarded_proto
    return _request(headers)


def test_same_origin_accepted() -> None:
    assert _origin_allowed(_req(origin="http://testserver"), [])
    # Implicit default ports normalize: :80 == http default, :443 == https default.
    assert _origin_allowed(_req(origin="http://testserver:80"), [])
    assert _origin_allowed(
        _req("app.example:443", origin="https://app.example", forwarded_proto="https"), []
    )


def test_different_hostname_rejected() -> None:
    assert not _origin_allowed(_req(origin="http://evil.example"), [])
    assert not _origin_allowed(_req(origin="http://testserver.evil.example"), [])
    assert not _origin_allowed(_req(origin="http://evil-testserver"), [])
    # Subdomain is NOT same-origin with the parent host.
    assert not _origin_allowed(_req("example.org", origin="http://app.example.org"), [])


def test_different_port_rejected() -> None:
    assert not _origin_allowed(_req(origin="http://testserver:8443"), [])
    assert not _origin_allowed(
        _req("app.example:443", origin="https://app.example:8443", forwarded_proto="https"), []
    )
    # http default port 80 != https port 443 even on the same hostname.
    assert not _origin_allowed(
        _req("app.example:443", origin="https://app.example:80", forwarded_proto="https"), []
    )


def test_different_scheme_rejected() -> None:
    # Host is served over http; https origin of the same host/port is different.
    assert not _origin_allowed(_req(origin="https://testserver"), [])
    assert not _origin_allowed(
        _req("app.example:443", origin="http://app.example", forwarded_proto="https"), []
    )
    assert not _origin_allowed(_req(origin="ftp://testserver"), [])


def test_allowlist_matches_full_origin_only() -> None:
    allowed = ["https://allowed.example:8443"]
    assert _origin_allowed(_req(origin="https://allowed.example:8443"), allowed)
    # Same host, different scheme or port -> NOT allowed by the allowlist entry.
    assert not _origin_allowed(_req(origin="http://allowed.example:8443"), allowed)
    assert not _origin_allowed(_req(origin="https://allowed.example:443"), allowed)
    assert not _origin_allowed(_req(origin="https://allowed.example"), allowed)
    assert not _origin_allowed(_req(origin="https://sub.allowed.example:8443"), allowed)


def test_origin_with_spoofed_host_header_rejected() -> None:
    # Attacker controls Origin but Host stays the real one -> mismatch.
    assert not _origin_allowed(
        _req(origin="http://attacker.example", referer="http://attacker.example/x"), []
    )
    # Malformed Host header (userinfo/slash) fails closed.
    assert not _origin_allowed(_req("evil.example/path", origin="http://evil.example"), [])
    assert not _origin_allowed(_req("user@testserver", origin="http://testserver"), [])


def test_invalid_or_absent_origin_and_referer() -> None:
    # Absent both: non-browser client (CSRF header requirement still applies).
    assert _origin_allowed(_req(), [])
    # Malformed Origin / Referer -> reject.
    for bad in (
        "not a url",
        "://",
        "http://",
        "http://exa mple.com",
        "javascript:alert(1)",
        "//testserver",
    ):
        assert not _origin_allowed(_req(origin=bad), []), bad
        assert not _origin_allowed(_req(referer=bad), []), bad
    # Referer is normalized to its origin and compared fully.
    assert _origin_allowed(_req(referer="http://testserver/app/page?x=1"), [])
    assert not _origin_allowed(_req(referer="http://evil.example/page"), [])


def test_normalize_origin_effective_ports() -> None:
    assert _normalize_origin("http://Example.COM") == ("http", "example.com", 80)
    assert _normalize_origin("https://example.com") == ("https", "example.com", 443)
    assert _normalize_origin("https://example.com:8443/path") == ("https", "example.com", 8443)
    assert _normalize_origin("http://example.com:notaport") is None
    assert _normalize_origin("mailto:user@example.com") is None
