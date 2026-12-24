"""Compose configuration validity and topology isolation (real `docker compose`)."""

from __future__ import annotations

import json

import pytest

from .conftest import compose_args, run

pytestmark = pytest.mark.usefixtures("require_docker", "dev_secrets")


@pytest.mark.parametrize("profile", ["dev", "test"])
def test_compose_config_valid(profile: str) -> None:
    result = run([*compose_args(profile), "config", "-q"])
    assert result.returncode == 0, result.stderr


def _config_json(profile: str = "dev") -> dict:
    result = run([*compose_args(profile), "config", "--format", "json"])
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_only_caddy_publishes_ports_80_443() -> None:
    config = _config_json()
    for name, service in config["services"].items():
        ports = service.get("ports") or []
        if name == "caddy":
            published = {p["published"] for p in ports}
            assert published == {"80", "443"}
        else:
            assert not ports, f"{name} must not publish host ports"


def test_internal_network_has_no_egress() -> None:
    config = _config_json()
    assert config["networks"]["internal"]["internal"] is True


def test_no_docker_socket_and_no_privileged() -> None:
    config = _config_json()
    for name, service in config["services"].items():
        assert not service.get("privileged", False), f"{name} is privileged"
        for volume in service.get("volumes") or []:
            source = volume.get("source", "")
            assert "docker.sock" not in source, f"{name} mounts docker socket"


def test_api_hardened() -> None:
    config = _config_json()
    api = config["services"]["api"]
    assert "no-new-privileges:true" in api.get("security_opt", [])
    assert api.get("cap_drop") == ["ALL"]
    assert api.get("read_only") is True


def test_startup_order_uses_health_conditions() -> None:
    config = _config_json()
    assert config["services"]["caddy"]["depends_on"]["api"]["condition"] == "service_healthy"
    assert config["services"]["api"]["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert config["services"]["api"]["depends_on"]["redis"]["condition"] == "service_healthy"


def test_external_images_pinned_by_digest() -> None:
    config = _config_json()
    for name in ("caddy", "postgres", "redis", "tusd"):
        assert "@sha256:" in config["services"][name]["image"], f"{name} image not digest-pinned"


def test_all_services_have_healthchecks_and_restart() -> None:
    config = _config_json("dev")
    for name, service in config["services"].items():
        assert service.get("healthcheck"), f"{name} has no healthcheck"
        assert service.get("restart") == "unless-stopped", f"{name} restart policy"


def test_no_secrets_inline_in_compose_environment() -> None:
    config = _config_json()
    for name, service in config["services"].items():
        env = service.get("environment") or {}
        for key, value in env.items():
            assert "PASSWORD" not in key or key.endswith("_FILE"), (
                f"{name}: secret-looking variable {key} inline in environment"
            )
            if isinstance(value, str):
                assert "BEGIN" not in value or "PRIVATE" not in value
