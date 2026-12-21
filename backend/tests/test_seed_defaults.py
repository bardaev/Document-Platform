from __future__ import annotations

import json
import re

from app.core.settings_defaults import default_settings


def test_required_defaults_from_docs() -> None:
    defaults = default_settings()
    assert defaults["resources.mode"] == "adaptive"
    assert defaults["security.clamav.mode"] == "required"
    assert defaults["security.verapdf.enabled"] is True
    assert defaults["resources.ceiling.memory_bytes"] is None
    assert defaults["resources.reserve.memory.pct"] == 10
    assert defaults["resources.reserve.memory.floor_bytes"] == 1024**3
    assert defaults["resources.admission.disk_min_free_gb"] == 20
    assert defaults["resources.admission.queue_depth_cap"] == 500
    assert defaults["resources.monitor_interval_s"] == 5
    assert defaults["resources.recovery_hysteresis_s"] == 300
    assert defaults["resources.fallback.min_budget_bytes"] == 512 * 1024**2
    assert defaults["resources.isolation.mode"] == "auto"
    assert defaults["quota.user_bytes"] is None
    assert defaults["backup.offsite.required"] is True


def test_per_job_protective_caps_match_resource_doc() -> None:
    defaults = default_settings()
    assert defaults["resources.per_job.office.ram_max_bytes"] == 4 * 1024**3
    assert defaults["resources.per_job.pdf.ram_max_bytes"] == 2 * 1024**3
    assert defaults["resources.per_job.ocr.ram_max_bytes"] == 6 * 1024**3
    assert defaults["resources.per_job.image.ram_max_bytes"] == 2 * 1024**3
    assert defaults["resources.per_job.text.ram_max_bytes"] == 1 * 1024**3
    assert defaults["resources.per_job.maintenance.ram_max_bytes"] == 512 * 1024**2
    assert defaults["resources.per_job.ocr.timeout_hard"] == 3600
    assert defaults["resources.per_job.office.max_input_bytes"] == 512 * 1024**2
    for family in ("office", "pdf", "ocr", "image", "text", "maintenance"):
        assert defaults[f"resources.per_job.{family}.nproc"] == 64
        assert defaults[f"resources.per_worker.{family}.concurrency_cap"] is None


def test_quality_thresholds_match_qa_doc() -> None:
    defaults = default_settings()
    assert defaults["qa.visual.dpi"] == 150
    assert defaults["qa.visual.max_pages"] == 5
    assert defaults["qa.visual.thresholds"]["fidelity_first"] == {"pass": 0.92, "fail": 0.85}
    assert defaults["qa.visual.thresholds"]["editable"] == {"pass": 0.90, "fail": 0.80}
    assert defaults["qa.visual.thresholds"]["compact"] == {"warn": 0.70}
    assert defaults["qa.ocr.confidence"] == {"pass": 80, "fail": 60}
    assert defaults["qa.fonts.archival_require_embedded"] is True
    assert defaults["qa.timeout_fraction"] == 0.2


def test_retention_defaults_match_database_doc() -> None:
    defaults = default_settings()
    assert defaults["retention.files_trashed_days"] == 30
    assert defaults["retention.objects_gc_grace_days"] == 7
    assert defaults["retention.upload_sessions_hours"] == 24
    assert defaults["retention.events_days"] == 365
    assert defaults["retention.job_attempts_days"] == 180
    assert defaults["retention.notifications_days"] == 90
    assert defaults["retention.notifications_read_days"] == 30
    assert defaults["retention.resource_samples_raw_days"] == 7
    assert defaults["retention.resource_samples_hourly_days"] == 90
    assert defaults["retention.resource_budget_history_days"] == 90
    assert defaults["retention.backups_daily"] == 7
    assert defaults["retention.backups_weekly"] == 4
    assert defaults["retention.backups_monthly"] == 6


def test_seed_contains_no_secrets() -> None:
    serialized = json.dumps(default_settings())
    assert not re.search(r"(password|secret|token|BEGIN [A-Z ]*PRIVATE KEY)", serialized, re.I)
    assert defaults_are_json_serializable()


def defaults_are_json_serializable() -> bool:
    json.dumps(default_settings())
    return True
