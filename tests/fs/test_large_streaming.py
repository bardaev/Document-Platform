"""1 GiB streaming on the host FS layer: hash / seal / read / verify, flat RSS.

Method: resource.getrusage(RUSAGE_SELF).ru_maxrss (KiB on Linux). Storage root
is disk-backed (/var/tmp) — /tmp may be tmpfs. Run: make test-storage-large.
"""

from __future__ import annotations

import hashlib
import os
import resource
import shutil
from pathlib import Path

import pytest

from app.storage.hashing import CHUNK_SIZE, stream_sha256_file
from app.storage.objects import ObjectStore

pytestmark = pytest.mark.large

ROOT = Path("/var/tmp") / f"dp-fs-large-{os.getpid()}"
ONE_GIB = 1024**3


@pytest.fixture
def large_store() -> ObjectStore:
    (ROOT / "metadata" / "locks").mkdir(parents=True, exist_ok=True)
    yield ObjectStore(ROOT)
    shutil.rmtree(ROOT, ignore_errors=True)


def test_1gib_hash_seal_read_verify_flat_ram(large_store: ObjectStore) -> None:
    baseline = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    source = ROOT / "staging-source.bin"
    block = bytes(range(256)) * (CHUNK_SIZE // 256)
    with open(source, "wb") as out:
        written = 0
        while written < ONE_GIB:
            piece = block[: min(CHUNK_SIZE, ONE_GIB - written)]
            out.write(piece)
            written += len(piece)
    assert source.stat().st_size == ONE_GIB

    sha, size = stream_sha256_file(source)
    assert size == ONE_GIB
    large_store.seal_from(source, sha, size)
    assert not source.exists()

    digest = hashlib.sha256()
    read_back = 0
    for chunk in large_store.open_range(sha):
        digest.update(chunk)
        read_back += len(chunk)
    assert read_back == ONE_GIB
    assert digest.hexdigest() == sha

    verified_sha, verified_size = large_store.verify(sha, ONE_GIB)
    assert verified_sha == sha and verified_size == ONE_GIB

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    assert peak - baseline < 256 * 1024, f"RSS grew {peak - baseline} KiB"
    assert peak < 450 * 1024, f"peak RSS {peak} KiB too high"
    large_store.remove(sha)
