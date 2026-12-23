"""1 GiB streaming test on real PG17 + disk-backed storage (RAM must stay flat).

Method: resource.getrusage(RUSAGE_SELF).ru_maxrss (KiB on Linux) — process peak
RSS. The payload is a 1 GiB stored ZIP written/read in 8 MiB chunks; hashing,
promote, chunked read-back and integrity sweep must not grow RSS linearly.
"""

from __future__ import annotations

import hashlib
import resource
import uuid
import zipfile
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest

from app.storage.hashing import CHUNK_SIZE, stream_sha256_file

LARGE_ROOT = Path("/srv/document-platform-large")
ONE_GIB = 1024**3
RSS_DELTA_LIMIT_KIB = 256 * 1024  # 256 MiB growth budget
RSS_ABS_LIMIT_KIB = 450 * 1024  # absolute peak budget (< 512M container limit)

pytestmark = pytest.mark.large


def _pattern_chunks(total: int) -> Iterator[bytes]:
    block = bytes(range(256)) * (CHUNK_SIZE // 256)
    written = 0
    while written < total:
        piece = block[: min(CHUNK_SIZE, total - written)]
        written += len(piece)
        yield piece


@pytest.fixture(scope="module")
def large_sm() -> Iterator[object]:
    from app.core.config import get_settings
    from app.core.db import create_sync_engine_from_settings, sync_session_factory
    from app.storage.service import StorageManager

    if not LARGE_ROOT.parent.exists():
        pytest.skip(f"{LARGE_ROOT} mount not present (test profile large bind)")
    for sub in ("staging/uploads", "objects", "quarantine", "metadata/locks", "work", "logs"):
        (LARGE_ROOT / sub).mkdir(parents=True, exist_ok=True)
    engine = create_sync_engine_from_settings(get_settings())
    yield StorageManager(LARGE_ROOT, sync_session_factory(engine))
    engine.dispose()


def test_1gib_hash_promote_read_integrity_flat_ram(
    large_sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = large_sm  # type: ignore[assignment]
    baseline_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

    staging = manager.staging_uploads / str(uuid.uuid4())
    with (
        zipfile.ZipFile(staging, "w", compression=zipfile.ZIP_STORED) as archive,
        archive.open("big.bin", "w") as entry,
    ):
        for chunk in _pattern_chunks(ONE_GIB):
            entry.write(chunk)
    assert staging.stat().st_size >= ONE_GIB

    sha, size = stream_sha256_file(staging)
    assert size >= ONE_GIB

    with manager.session_factory() as session:
        result = manager.promote(
            session,
            source=staging,
            owner_id=uuid.UUID(user_id),
            name="huge.zip",
            declared_ext="zip",
        )
    assert not result.quarantined
    assert result.size == size

    digest = hashlib.sha256()
    read_back = 0
    for chunk in manager.open_range(result.sha256):
        digest.update(chunk)
        read_back += len(chunk)
    assert read_back == size
    assert digest.hexdigest() == sha

    report = manager.integrity_sweep()
    assert report.ok >= 1
    assert not report.sha_mismatches and not report.size_mismatches

    peak_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    growth_kib = peak_kib - baseline_kib
    assert growth_kib < RSS_DELTA_LIMIT_KIB, f"RSS grew {growth_kib} KiB during 1 GiB ops"
    assert peak_kib < RSS_ABS_LIMIT_KIB, f"peak RSS {peak_kib} KiB exceeds budget"

    # cleanup: purge path keeps invariants; object removed via GC after grace bypass
    manager.trash(result.file_id)
    manager.purge(result.file_id)
    rw.execute(
        "UPDATE objects SET created_at = now() - interval '30 days' WHERE id = %s",
        (str(result.object_id),),
    )
    gc_report = manager.gc()
    assert gc_report.objects_removed >= 1
    assert not manager.store.exists(sha)
