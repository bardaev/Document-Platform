from __future__ import annotations

from sqlalchemy import ARRAY, BigInteger, Boolean, DateTime, Enum, ForeignKey, Text
from sqlalchemy.dialects.postgresql import INET, JSONB

from app.core.db_types import PG_LSN
from app.models import target_metadata as metadata

EXPECTED_TABLES = {
    "users",
    "refresh_tokens",
    "api_keys",
    "user_quotas",
    "folders",
    "objects",
    "files",
    "trash_batches",
    "upload_sessions",
    "jobs",
    "job_inputs",
    "job_outputs",
    "job_attempts",
    "events",
    "notifications",
    "audit_log",
    "plugins",
    "plugin_versions",
    "resource_samples",
    "resource_samples_hourly",
    "resource_budget_history",
    "resource_usage_stats",
    "settings",
    "backups",
}

EXPECTED_ENUMS = {
    "user_role",
    "file_status",
    "scan_status",
    "job_status",
    "job_type",
    "job_family",
    "quality_profile",
    "quality_verdict",
    "plugin_status",
    "backup_kind",
    "backup_status",
}


def test_all_tables_present() -> None:
    assert set(metadata.tables) == EXPECTED_TABLES


def test_all_enums_present_with_exact_values() -> None:
    enums = {
        column.type.name: column.type
        for table in metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, Enum)
    }
    assert set(enums) == EXPECTED_ENUMS
    assert enums["job_status"].enums == [
        "queued",
        "validating",
        "processing",
        "succeeded",
        "failed",
        "cancel_requested",
        "cancelled",
        "retrying",
    ]
    assert enums["user_role"].enums == ["admin", "user"]
    assert enums["scan_status"].enums == [
        "pending",
        "scanning",
        "clean",
        "infected",
        "suspicious",
        "skipped",
        "error",
    ]


def test_uuid_pk_with_server_default() -> None:
    users = metadata.tables["users"]
    assert str(users.c.id.server_default.arg) == "gen_random_uuid()"
    events = metadata.tables["events"]
    assert isinstance(events.c.seq.type, BigInteger)
    assert events.c.seq.primary_key
    assert events.c.id.unique


def test_bigserial_tables() -> None:
    for name in ("events", "audit_log", "resource_samples", "job_attempts"):
        pk = metadata.tables[name].primary_key.columns
        assert len(pk) == 1
        column = next(iter(pk))
        assert isinstance(column.type, BigInteger)
        assert column.autoincrement is True


def test_special_column_types() -> None:
    assert isinstance(metadata.tables["backups"].c.db_lsn.type, PG_LSN)
    assert isinstance(metadata.tables["audit_log"].c.ip.type, INET)
    assert isinstance(metadata.tables["refresh_tokens"].c.ip.type, INET)
    assert isinstance(metadata.tables["jobs"].c.params.type, JSONB)
    assert isinstance(metadata.tables["api_keys"].c.scopes.type, ARRAY)
    assert isinstance(metadata.tables["users"].c.is_active.type, Boolean)
    assert isinstance(metadata.tables["users"].c.created_at.type, DateTime)
    assert metadata.tables["users"].c.created_at.type.timezone is True


def test_foreign_key_delete_rules() -> None:
    def fk(table: str, column: str) -> ForeignKey:
        fks = list(metadata.tables[table].c[column].foreign_keys)
        assert len(fks) == 1
        return fks[0]

    assert fk("files", "owner_id").ondelete == "RESTRICT"
    assert fk("files", "trash_batch_id").ondelete == "RESTRICT"
    assert fk("trash_batches", "owner_id").ondelete == "RESTRICT"
    assert fk("trash_batches", "actor_id").ondelete == "RESTRICT"
    assert fk("jobs", "owner_id").ondelete == "RESTRICT"
    assert fk("job_inputs", "job_id").ondelete == "CASCADE"
    assert fk("job_inputs", "file_id").ondelete == "RESTRICT"
    assert fk("job_outputs", "job_id").ondelete == "CASCADE"
    assert fk("refresh_tokens", "user_id").ondelete == "CASCADE"
    assert fk("api_keys", "user_id").ondelete == "CASCADE"
    assert fk("notifications", "user_id").ondelete == "CASCADE"
    assert fk("plugin_versions", "plugin_id").ondelete == "CASCADE"
    assert fk("folders", "owner_id").ondelete == "RESTRICT"
    assert fk("folders", "trash_batch_id").ondelete == "RESTRICT"


def test_deferrable_active_version_fk() -> None:
    fk = next(iter(metadata.tables["plugins"].c.active_version_id.foreign_keys))
    assert fk.deferrable is True
    assert fk.initially == "DEFERRED"
    assert fk.use_alter is True
    assert fk.column.table.name == "plugin_versions"


def test_cyclic_files_jobs_fk_use_alter() -> None:
    fk = next(iter(metadata.tables["files"].c.origin_job_id.foreign_keys))
    assert fk.use_alter is True
    assert fk.column.table.name == "jobs"


def test_partial_and_unique_indexes() -> None:
    indexes = {index.name: index for table in metadata.tables.values() for index in table.indexes}
    assert indexes["ux_files_ready_name"].unique is True
    assert indexes["ux_files_ready_name"].dialect_options["postgresql"]["where"] is not None
    assert (
        indexes["ux_files_ready_name"].dialect_options["postgresql"]["nulls_not_distinct"] is True
    )
    for name in (
        "ix_files_folder",
        "ix_files_trashed",
        "ix_files_trash_batch",
        "ix_folders_trash_batch",
        "ix_folders_owner_trashed",
        "ix_folders_owner_parent_trashed",
        "ix_upload_sessions_folder_active",
        "ux_folders_active_name",
        "ix_jobs_lease",
        "ix_jobs_retry",
        "ix_jobs_dispatch",
        "ix_jobs_parent",
        "ix_events_outbox",
        "ix_notifications_unread",
        "ix_refresh_user_active",
        "ix_objects_zero_refs",
    ):
        assert indexes[name].dialect_options["postgresql"]["where"] is not None, name


def test_unique_constraints() -> None:
    jobs = metadata.tables["jobs"]
    unique_sets = {tuple(c.name for c in constraint.columns) for constraint in jobs.constraints}
    assert ("owner_id", "idempotency_key") in unique_sets
    assert metadata.tables["objects"].c.sha256.unique is True
    assert metadata.tables["api_keys"].c.key_hash.unique is True
    assert metadata.tables["refresh_tokens"].c.token_hash.unique is True


def test_folders_active_unique_index_nulls_not_distinct() -> None:
    folders = metadata.tables["folders"]
    index = next(index for index in folders.indexes if index.name == "ux_folders_active_name")
    assert tuple(c.name for c in index.columns) == ("owner_id", "parent_id", "name")
    assert index.unique is True
    assert index.dialect_options["postgresql"]["nulls_not_distinct"] is True
    assert index.dialect_options["postgresql"]["where"] is not None
    assert not any(
        type(c).__name__ == "UniqueConstraint" and c.name == "uq_folders_owner_parent_name"
        for c in folders.constraints
    )


def test_check_constraints_present() -> None:
    from sqlalchemy import CheckConstraint

    checks = {
        constraint.name
        for table in metadata.tables.values()
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }
    assert "ck_users_username_length" in checks
    assert "ck_objects_ref_count_non_negative" in checks
    assert "ck_objects_size_non_negative" in checks
    assert "ck_objects_sha256_format" in checks
    assert "ck_jobs_priority_range" in checks
    assert "ck_jobs_progress_range" in checks
    assert "ck_files_name_length" in checks
    assert "ck_files_trashed_requires_batch" in checks
    assert "ck_files_trash_batch_status" in checks
    assert "ck_trash_batches_root_type" in checks
    assert "ck_folders_name_length" in checks
    assert "ck_folders_deleted_requires_trashed" in checks
    assert "ck_folders_trashed_requires_batch" in checks


def test_server_defaults() -> None:
    assert str(metadata.tables["users"].c.role.server_default.arg) == "user"
    assert str(metadata.tables["jobs"].c.status.server_default.arg) == "queued"
    assert str(metadata.tables["objects"].c.ref_count.server_default.arg) == "0"
    assert str(metadata.tables["files"].c.status.server_default.arg) == "staged"
    assert str(metadata.tables["files"].c.scan_status.server_default.arg) == "pending"
    assert metadata.tables["users"].c.username.nullable is False
    assert isinstance(metadata.tables["users"].c.username.type, Text)
