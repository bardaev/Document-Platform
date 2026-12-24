"""REAL load tests (stage 4): 1–2 GiB uploads, 20 concurrent sessions, RAM.

Run inside the api container against real tusd (make test-tus-load). API RSS
is sampled from /proc of the uvicorn process during transfers; tusd container
memory is sampled host-side by the Makefile target (docker stats).
"""

from __future__ import annotations

import contextlib
import threading
import time
from pathlib import Path

import httpx
import pytest

from .conftest import create_upload, head_offset, patch_chunk, upload_id, upload_status

pytestmark = pytest.mark.load

MIB = 1024 * 1024


def _uvicorn_pid() -> int | None:
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode()
        except OSError:
            continue
        if "uvicorn" in cmdline and "app.main:app" in cmdline:
            return int(entry.name)
    return None


def _rss_kib(pid: int) -> int:
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    return 0


class RssSampler:
    def __init__(self) -> None:
        self.pid = _uvicorn_pid()
        self.max_kib = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            if self.pid is not None:
                with contextlib.suppress(OSError):
                    self.max_kib = max(self.max_kib, _rss_kib(self.pid))
            time.sleep(0.2)

    def __enter__(self) -> RssSampler:
        if self.pid is not None:
            self.max_kib = _rss_kib(self.pid)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    @property
    def delta_mib(self) -> float:
        if self.pid is None:
            return 0.0
        return max(0.0, (self.max_kib - _rss_kib(self.pid)) / 1024)


def test_load_1gib_with_interrupt_and_resume(client: httpx.Client, auth: str) -> None:
    size = 1024 * MIB
    chunk = 8 * MIB
    location = create_upload(client, auth, size, "load-1g.bin")
    sid = upload_id(location)
    block = bytes(range(256)) * (chunk // 256)
    with RssSampler() as sampler:
        offset = 0
        while offset < 512 * MIB:
            resp = patch_chunk(client, auth, location, offset, block)
            assert resp.status_code == 204
            offset += chunk

        # Break the connection mid-chunk at ~512 MiB.
        def broken():
            yield block[: chunk // 2]
            raise ConnectionError("load test interrupt")

        with pytest.raises((httpx.HTTPError, ConnectionError)):
            client.patch(
                location,
                headers={
                    "Tus-Resumable": "1.0.0",
                    "Authorization": auth,
                    "Upload-Offset": str(offset),
                    "Content-Type": "application/offset+octet-stream",
                    "Content-Length": str(chunk),
                },
                content=broken(),
            )
        offset = head_offset(client, auth, location)
        assert offset == 512 * MIB + chunk // 2
        while offset < size:
            piece = block[: min(chunk, size - offset)]
            resp = patch_chunk(client, auth, location, offset, piece)
            assert resp.status_code == 204
            offset += len(piece)
        assert sampler.delta_mib < 256, f"API RSS grew {sampler.delta_mib:.0f} MiB"
    status = upload_status(client, auth, sid)
    assert status["status"] == "finished"
    assert status["offset"] == size
    # The synthetic repeating-byte payload triggers the structural entropy
    # warning (warn does not block: the file is still ready).
    assert status["scan_status"] in ("clean", "skipped", "suspicious")


def test_load_2gib_straight(client: httpx.Client, auth: str) -> None:
    size = 2048 * MIB
    chunk = 32 * MIB
    location = create_upload(client, auth, size, "load-2g.bin")
    sid = upload_id(location)
    block = bytes(range(256)) * (chunk // 256)
    with RssSampler() as sampler:
        offset = 0
        while offset < size:
            piece = block[: min(chunk, size - offset)]
            resp = patch_chunk(client, auth, location, offset, piece)
            assert resp.status_code == 204
            offset += len(piece)
        assert sampler.delta_mib < 256, f"API RSS grew {sampler.delta_mib:.0f} MiB"
    status = upload_status(client, auth, sid)
    assert status["status"] == "finished"
    assert status["offset"] == size


def test_load_20_concurrent_sessions(client: httpx.Client, auth: str) -> None:
    size = 4 * MIB
    chunk = 1 * MIB
    errors: list[Exception] = []
    results: list[dict] = []
    lock = threading.Lock()
    barrier = threading.Barrier(20, timeout=120)

    def worker(index: int) -> None:
        try:
            with httpx.Client(base_url=client.base_url, timeout=300.0) as own:
                location = create_upload(own, auth, size, f"par-{index}.bin")
                sid = upload_id(location)
                barrier.wait()
                offset = 0
                while offset < size:
                    resp = patch_chunk(own, auth, location, offset, b"q" * chunk)
                    assert resp.status_code == 204, (
                        f"worker={index} offset={offset} status={resp.status_code} body={resp.text}"
                    )
                    assert int(resp.headers["Upload-Offset"]) == offset + chunk
                    offset += chunk
                status = upload_status(own, auth, sid)
                with lock:
                    results.append(status)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=600)
    assert not any(t.is_alive() for t in threads), "concurrent uploads hung"
    assert not errors, errors[:3]
    assert len(results) == 20
    assert all(s["status"] == "finished" and s["offset"] == size for s in results)
    assert len({s["file_id"] for s in results}) == 20
