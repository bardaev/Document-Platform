"""Worker image: non-root, tool presence/versions, hardened runtime compatibility."""

from __future__ import annotations

import json

import pytest

from .conftest import REPO_ROOT, WORKER_IMAGE, run

pytestmark = pytest.mark.worker

EXPECTED_MANIFEST = REPO_ROOT / "backend" / "workers" / "tools-manifest.expected.json"


@pytest.fixture(scope="module")
def worker_image(require_docker: None) -> str:
    inspect = run(["docker", "image", "inspect", WORKER_IMAGE])
    if inspect.returncode != 0:
        pytest.skip(
            f"{WORKER_IMAGE} not built — run 'make build-worker' (worker tests not executed)"
        )
    return WORKER_IMAGE


def test_worker_runs_as_non_root_10001(worker_image: str) -> None:
    result = run(["docker", "run", "--rm", "--entrypoint", "id", worker_image])
    assert result.returncode == 0, result.stderr
    assert "uid=10001" in result.stdout
    assert "gid=10001" in result.stdout
    assert "uid=0" not in result.stdout


def test_image_config_user(worker_image: str) -> None:
    result = run(["docker", "image", "inspect", worker_image])
    config = json.loads(result.stdout)[0]["Config"]
    assert config["User"] == "10001:10001"


def test_tools_manifest_matches_expected(worker_image: str) -> None:
    result = run(["docker", "run", "--rm", worker_image], timeout=300)
    assert result.returncode == 0, result.stderr
    manifest = json.loads(result.stdout)
    assert EXPECTED_MANIFEST.exists(), "tools-manifest.expected.json must be committed"
    expected = json.loads(EXPECTED_MANIFEST.read_text())
    assert manifest["tools"] == expected["tools"], "tool versions drifted from expected manifest"
    assert manifest["apt"] == expected["apt"], "apt package set drifted from expected manifest"


def test_required_tools_present(worker_image: str) -> None:
    result = run(["docker", "run", "--rm", worker_image], timeout=300)
    manifest = json.loads(result.stdout)
    for tool in (
        "libreoffice",
        "pandoc",
        "qpdf",
        "poppler",
        "mupdf",
        "ocrmypdf",
        "tesseract",
        "libvips",
        "imagemagick",
        "verapdf",
        "restic",
        "java",
        "ghostscript",
    ):
        assert manifest["tools"].get(tool), f"{tool} missing"


def test_worker_runs_hardened_without_network(worker_image: str) -> None:
    result = run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            worker_image,
        ],
        timeout=300,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["tools"]["restic"]


def test_no_docker_socket_in_image(worker_image: str) -> None:
    result = run(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "sh",
            worker_image,
            "-c",
            "test ! -e /var/run/docker.sock",
        ]
    )
    assert result.returncode == 0
