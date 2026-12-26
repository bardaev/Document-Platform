"""Constraint enforcement verified with real SQL on PostgreSQL 17."""

from __future__ import annotations

import uuid

import psycopg
import pytest
from psycopg import errors


def test_idempotency_key_unique_per_owner(rw: psycopg.Connection, user_id: str) -> None:
    rw.execute(
        "INSERT INTO jobs (owner_id, type, family, idempotency_key) "
        "VALUES (%s, 'convert', 'office', 'dup-key')",
        (user_id,),
    )
    with pytest.raises(errors.UniqueViolation):
        rw.execute(
            "INSERT INTO jobs (owner_id, type, family, idempotency_key) "
            "VALUES (%s, 'convert', 'office', 'dup-key')",
            (user_id,),
        )
    other = rw.execute(
        "INSERT INTO users (username, password_hash) VALUES ('other', 'x') RETURNING id"
    ).fetchone()[0]
    rw.execute(
        "INSERT INTO jobs (owner_id, type, family, idempotency_key) "
        "VALUES (%s, 'convert', 'office', 'dup-key')",
        (other,),
    )
    rw.execute(
        "INSERT INTO jobs (owner_id, type, family) VALUES (%s, 'convert', 'office')",
        (user_id,),
    )
    rw.execute(
        "INSERT INTO jobs (owner_id, type, family) VALUES (%s, 'convert', 'office')",
        (user_id,),
    )


def test_object_sha256_unique_and_format(rw: psycopg.Connection) -> None:
    sha = "b" * 64
    rw.execute(
        "INSERT INTO objects (sha256, size, storage_path) VALUES (%s, 1, 'objects/bb')", (sha,)
    )
    with pytest.raises(errors.UniqueViolation):
        rw.execute(
            "INSERT INTO objects (sha256, size, storage_path) VALUES (%s, 2, 'objects/bb')",
            (sha,),
        )
    with pytest.raises(errors.CheckViolation):
        rw.execute(
            "INSERT INTO objects (sha256, size, storage_path) VALUES ('ZZ', 1, 'objects/zz')"
        )
    with pytest.raises(errors.CheckViolation):
        rw.execute(
            "INSERT INTO objects (sha256, size, storage_path, ref_count) "
            "VALUES (%s, 1, 'objects/cc', -1)",
            ("c" * 64,),
        )
    with pytest.raises(errors.CheckViolation):
        rw.execute(
            "INSERT INTO objects (sha256, size, storage_path) VALUES (%s, -5, 'objects/dd')",
            ("d" * 64,),
        )


def test_token_hashes_unique(rw: psycopg.Connection, user_id: str) -> None:
    rw.execute(
        "INSERT INTO api_keys (user_id, name, key_prefix, key_hash) "
        "VALUES (%s, 'k1', 'dpk_12345678', 'hash-a')",
        (user_id,),
    )
    with pytest.raises(errors.UniqueViolation):
        rw.execute(
            "INSERT INTO api_keys (user_id, name, key_prefix, key_hash) "
            "VALUES (%s, 'k2', 'dpk_87654321', 'hash-a')",
            (user_id,),
        )
    rw.execute(
        "INSERT INTO refresh_tokens (user_id, token_hash, family_id, expires_at) "
        "VALUES (%s, 'rt-a', gen_random_uuid(), now() + interval '1 day')",
        (user_id,),
    )
    with pytest.raises(errors.UniqueViolation):
        rw.execute(
            "INSERT INTO refresh_tokens (user_id, token_hash, family_id, expires_at) "
            "VALUES (%s, 'rt-a', gen_random_uuid(), now() + interval '1 day')",
            (user_id,),
        )


def test_username_length_check(rw: psycopg.Connection) -> None:
    with pytest.raises(errors.CheckViolation):
        rw.execute("INSERT INTO users (username, password_hash) VALUES ('ab', 'x')")
    rw.execute("INSERT INTO users (username, password_hash) VALUES ('abc', 'x')")


def test_jobs_priority_progress_checks(rw: psycopg.Connection, user_id: str) -> None:
    with pytest.raises(errors.CheckViolation):
        rw.execute(
            "INSERT INTO jobs (owner_id, type, family, priority) VALUES (%s, 'convert', 'pdf', 10)",
            (user_id,),
        )
    with pytest.raises(errors.CheckViolation):
        rw.execute(
            "INSERT INTO jobs (owner_id, type, family, progress) "
            "VALUES (%s, 'convert', 'pdf', 101)",
            (user_id,),
        )


def test_ready_file_name_partial_unique_including_root(
    rw: psycopg.Connection, user_id: str
) -> None:
    sha = "e" * 64
    rw.execute(
        "INSERT INTO objects (id, sha256, size, storage_path, ref_count) "
        "VALUES ('44444444-4444-4444-4444-444444444444', %s, 1, 'objects/ee', 2)",
        (sha,),
    )
    base = (
        "INSERT INTO files (owner_id, folder_id, object_id, name, size, sha256, mime_type, status) "
        "VALUES (%s, NULL, '44444444-4444-4444-4444-444444444444', "
        "%s, 1, %s, 'application/pdf', %s)"
    )
    rw.execute(base, (user_id, "doc.pdf", sha, "ready"))
    with pytest.raises(errors.UniqueViolation):
        rw.execute(base, (user_id, "doc.pdf", sha, "ready"))
    batch = rw.execute(
        "INSERT INTO trash_batches (owner_id, root_type, root_id) "
        "VALUES (%s, 'file', gen_random_uuid()) RETURNING id",
        (user_id,),
    ).fetchone()[0]
    rw.execute(
        "INSERT INTO files (owner_id, folder_id, object_id, name, size, sha256, mime_type, "
        "status, trash_batch_id) VALUES (%s, NULL, '44444444-4444-4444-4444-444444444444', "
        "%s, 1, %s, 'application/pdf', 'trashed', %s)",
        (user_id, "doc.pdf", sha, str(batch)),
    )
    rw.execute(base, (user_id, "doc.pdf", sha, "staged"))


def test_fk_restrict_protects_user_data(rw: psycopg.Connection, user_id: str) -> None:
    rw.execute(
        "INSERT INTO files (owner_id, name, size, sha256, mime_type) "
        "VALUES (%s, 'f.pdf', 1, %s, 'application/pdf')",
        (user_id, "f" * 64),
    )
    # ON DELETE RESTRICT blocks the delete; PG17 raises SQLSTATE 23503
    # (ForeignKeyViolation) for restrict checks on the referenced row.
    with pytest.raises(errors.ForeignKeyViolation):
        rw.execute("DELETE FROM users WHERE id = %s", (user_id,))
    assert rw.execute("SELECT count(*) FROM users WHERE id = %s", (user_id,)).fetchone()[0] == 1


def test_cascade_only_for_auxiliary_links(rw: psycopg.Connection, user_id: str) -> None:
    job = rw.execute(
        "INSERT INTO jobs (owner_id, type, family) VALUES (%s, 'convert', 'office') RETURNING id",
        (user_id,),
    ).fetchone()[0]
    file_id = rw.execute(
        "INSERT INTO files (owner_id, name, size, sha256, mime_type) "
        "VALUES (%s, 'in.pdf', 1, %s, 'application/pdf') RETURNING id",
        (user_id, "1" * 64),
    ).fetchone()[0]
    rw.execute("INSERT INTO job_inputs (job_id, file_id) VALUES (%s, %s)", (job, file_id))
    rw.execute(
        "INSERT INTO job_attempts (job_id, attempt_no, worker_id, lease_token) "
        "VALUES (%s, 1, 'w1', gen_random_uuid())",
        (job,),
    )
    rw.execute("DELETE FROM jobs WHERE id = %s", (job,))
    assert rw.execute("SELECT count(*) FROM job_inputs").fetchone()[0] == 0
    assert rw.execute("SELECT count(*) FROM job_attempts").fetchone()[0] == 0
    assert rw.execute("SELECT count(*) FROM files").fetchone()[0] == 1


def test_user_cascade_auxiliary_tables(rw: psycopg.Connection) -> None:
    uid = rw.execute(
        "INSERT INTO users (username, password_hash) VALUES ('cascade-user', 'x') RETURNING id"
    ).fetchone()[0]
    rw.execute(
        "INSERT INTO refresh_tokens (user_id, token_hash, family_id, expires_at) "
        "VALUES (%s, 'h', gen_random_uuid(), now() + interval '1 day')",
        (uid,),
    )
    rw.execute(
        "INSERT INTO notifications (user_id, type, title) VALUES (%s, 'job_done', 't')", (uid,)
    )
    rw.execute("DELETE FROM users WHERE id = %s", (uid,))
    assert rw.execute("SELECT count(*) FROM refresh_tokens").fetchone()[0] == 0
    assert rw.execute("SELECT count(*) FROM notifications").fetchone()[0] == 0


def test_enum_rejects_unknown_value(rw: psycopg.Connection, user_id: str) -> None:
    with pytest.raises(errors.InvalidTextRepresentation):
        rw.execute(
            "INSERT INTO jobs (owner_id, type, family, status) "
            "VALUES (%s, 'convert', 'office', 'not_a_status')",
            (user_id,),
        )


def test_deferrable_plugin_active_version(rw: psycopg.Connection) -> None:
    plugin_id = str(uuid.uuid4())
    version_id = str(uuid.uuid4())
    with rw.transaction():
        rw.execute(
            "INSERT INTO plugins (id, name, active_version_id) VALUES (%s, 'p-defer', %s)",
            (plugin_id, version_id),
        )
        rw.execute(
            "INSERT INTO plugin_versions "
            "(id, plugin_id, version, sdk_version, manifest, package_path, sha256) "
            "VALUES (%s, %s, '1.0.0', '1.0', '{}'::jsonb, 'plugins/p', %s)",
            (version_id, plugin_id, "2" * 64),
        )
    row = rw.execute("SELECT active_version_id FROM plugins WHERE id = %s", (plugin_id,)).fetchone()
    assert row is not None and str(row[0]) == version_id
    with pytest.raises(errors.ForeignKeyViolation), rw.transaction():
        rw.execute(
            "INSERT INTO plugins (id, name, active_version_id) "
            "VALUES (gen_random_uuid(), 'p-bad', gen_random_uuid())"
        )


def test_root_folder_name_unique_per_owner(rw: psycopg.Connection, user_id: str) -> None:
    # NULLS NOT DISTINCT: duplicate root folder names (parent_id IS NULL) rejected.
    rw.execute(
        "INSERT INTO folders (owner_id, parent_id, name) VALUES (%s, NULL, 'docs')",
        (user_id,),
    )
    with pytest.raises(errors.UniqueViolation):
        rw.execute(
            "INSERT INTO folders (owner_id, parent_id, name) VALUES (%s, NULL, 'docs')",
            (user_id,),
        )


def test_root_folders_with_different_names_allowed(rw: psycopg.Connection, user_id: str) -> None:
    rw.execute(
        "INSERT INTO folders (owner_id, parent_id, name) VALUES (%s, NULL, 'docs')",
        (user_id,),
    )
    rw.execute(
        "INSERT INTO folders (owner_id, parent_id, name) VALUES (%s, NULL, 'photos')",
        (user_id,),
    )
    assert (
        rw.execute("SELECT count(*) FROM folders WHERE owner_id = %s", (user_id,)).fetchone()[0]
        == 2
    )


def test_same_folder_name_under_different_parents_allowed(
    rw: psycopg.Connection, user_id: str
) -> None:
    parent_a = rw.execute(
        "INSERT INTO folders (owner_id, parent_id, name) VALUES (%s, NULL, 'a') RETURNING id",
        (user_id,),
    ).fetchone()[0]
    parent_b = rw.execute(
        "INSERT INTO folders (owner_id, parent_id, name) VALUES (%s, NULL, 'b') RETURNING id",
        (user_id,),
    ).fetchone()[0]
    rw.execute(
        "INSERT INTO folders (owner_id, parent_id, name) VALUES (%s, %s, 'sub')",
        (user_id, parent_a),
    )
    rw.execute(
        "INSERT INTO folders (owner_id, parent_id, name) VALUES (%s, %s, 'sub')",
        (user_id, parent_b),
    )
    assert rw.execute("SELECT count(*) FROM folders WHERE name = 'sub'").fetchone()[0] == 2


def test_same_folder_name_different_owners_allowed(rw: psycopg.Connection, user_id: str) -> None:
    other = rw.execute(
        "INSERT INTO users (username, password_hash) VALUES ('folder-other', 'x') RETURNING id"
    ).fetchone()[0]
    rw.execute(
        "INSERT INTO folders (owner_id, parent_id, name) VALUES (%s, NULL, 'docs')",
        (user_id,),
    )
    rw.execute(
        "INSERT INTO folders (owner_id, parent_id, name) VALUES (%s, NULL, 'docs')",
        (other,),
    )
    assert rw.execute("SELECT count(*) FROM folders WHERE name = 'docs'").fetchone()[0] == 2
