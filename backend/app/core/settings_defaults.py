"""Initial settings defaults (DATABASE.md §8) — values taken from the acting docs.

Seeded idempotently (ON CONFLICT DO NOTHING): admin-modified values are never
reset. This module only defines and stores configuration; no retention or
resource jobs are executed at stage 2.

Sources: RESOURCE_MANAGEMENT.md §3/§13, QUALITY_ASSURANCE.md §7,
DATABASE.md §7, STORAGE.md (quota), SECURITY.md / D-017 / D-014 / D-041.
"""

from __future__ import annotations

from typing import Any

GIB = 1024**3
MIB = 1024**2

# Protective per-job maxima (RESOURCE_MANAGEMENT.md §3) — safety boundaries,
# not a dynamic budget; modes never cancel them.
_PER_JOB: dict[str, dict[str, Any]] = {
    "office": {
        "ram_max_bytes": 4 * GIB,
        "cpu_cores": 2,
        "timeout_soft": 300,
        "timeout_hard": 600,
        "max_input_bytes": 512 * MIB,
    },
    "pdf": {
        "ram_max_bytes": 2 * GIB,
        "cpu_cores": 2,
        "timeout_soft": 120,
        "timeout_hard": 300,
        "max_input_bytes": 2 * GIB,
    },
    "ocr": {
        "ram_max_bytes": 6 * GIB,
        "cpu_cores": 4,
        "timeout_soft": 1800,
        "timeout_hard": 3600,
        "max_input_bytes": 1 * GIB,
    },
    "image": {
        "ram_max_bytes": 2 * GIB,
        "cpu_cores": 2,
        "timeout_soft": 60,
        "timeout_hard": 120,
        "max_input_bytes": 256 * MIB,
    },
    "text": {
        "ram_max_bytes": 1 * GIB,
        "cpu_cores": 1,
        "timeout_soft": 120,
        "timeout_hard": 240,
        "max_input_bytes": 64 * MIB,
    },
    "maintenance": {
        "ram_max_bytes": 512 * MIB,
        "cpu_cores": 0.5,
        "timeout_soft": 3600,
        "timeout_hard": 3900,
        "max_input_bytes": None,
    },
}


def default_settings() -> dict[str, Any]:
    settings: dict[str, Any] = {
        # Adaptive Resource Management (D-042, RESOURCE §13).
        "resources.mode": "adaptive",
        "resources.ceiling.memory_bytes": None,
        "resources.ceiling.memory_pct": None,
        "resources.ceiling.cpu_quota": None,
        "resources.ceiling.cpu_pct": None,
        "resources.ceiling.io_weight": None,
        "resources.ceiling.pids": None,
        "resources.reserve.memory.pct": 10,
        "resources.reserve.memory.floor_bytes": 1 * GIB,
        "resources.admission.disk_min_free_gb": 20,
        "resources.admission.disk_min_free_pct": 10,
        "resources.admission.queue_depth_cap": 500,
        "resources.pressure.io.some": 20,
        "resources.pressure.io.full": 10,
        "resources.pressure.cpu.some": 70,
        "resources.pressure.cpu.full": 50,
        "resources.pressure.memory.some": 10,
        "resources.pressure.memory.full": 5,
        "resources.dynamic_concurrency": True,
        "resources.monitor_interval_s": 5,
        "resources.recovery_hysteresis_s": 300,
        "resources.manual_pause": False,
        "resources.fallback.min_budget_bytes": 512 * MIB,
        "resources.isolation.mode": "auto",
        # Security (D-017 required fail-closed; D-014 veraPDF target enabled).
        "security.clamav.mode": "required",
        "security.verapdf.enabled": True,
        # Quota (STORAGE.md: unlimited by default for Personal Server).
        "quota.user_bytes": None,
        # Quality thresholds (QUALITY_ASSURANCE.md §7).
        "qa.visual.dpi": 150,
        "qa.visual.max_pages": 5,
        "qa.visual.thresholds": {
            "fidelity_first": {"pass": 0.92, "fail": 0.85},
            "editable": {"pass": 0.90, "fail": 0.80},
            "archival": {"pass": 0.92, "fail": 0.85},
            "compact": {"warn": 0.70},
        },
        "qa.ocr.confidence": {"pass": 80, "fail": 60},
        "qa.fonts.archival_require_embedded": True,
        "qa.pdfa.verapdf_enabled": True,
        "qa.timeout_fraction": 0.2,
        "qa.diff_retention_days": 30,
        # Retention policies (DATABASE.md §7) — stored only, jobs arrive later.
        "retention.files_trashed_days": 30,
        "retention.objects_gc_grace_days": 7,
        "retention.upload_sessions_hours": 24,
        "retention.work_orphan_hours": 24,
        "retention.events_days": 365,
        "retention.job_attempts_days": 180,
        "retention.notifications_days": 90,
        "retention.notifications_read_days": 30,
        "retention.resource_samples_raw_days": 7,
        "retention.resource_samples_hourly_days": 90,
        "retention.resource_budget_history_days": 90,
        "retention.resource_usage_stats_window_days": 30,
        "retention.backups_daily": 7,
        "retention.backups_weekly": 4,
        "retention.backups_monthly": 6,
        # Offsite backup (D-041): mandatory; repository address is a deployment
        # parameter (stage 22), never a secret value here.
        "backup.offsite.required": True,
        # Stage 5.4.1 download concurrency (SECURITY §9 / architecture §11.4).
        "rate_limit.download_concurrent": 4,
        "backup.offsite.repository": None,
    }
    for family, caps in _PER_JOB.items():
        for name, value in caps.items():
            settings[f"resources.per_job.{family}.{name}"] = value
        settings[f"resources.per_job.{family}.nproc"] = 64
        settings[f"resources.per_job.{family}.fsize_max_bytes"] = 10 * GIB
        # Per-worker ceilings: null = auto from environment (RESOURCE §13);
        # pids protective cap; concurrency_cap null = dynamic (D-042).
        settings[f"resources.per_worker.{family}.memory_max_bytes"] = None
        settings[f"resources.per_worker.{family}.cpu_quota"] = None
        settings[f"resources.per_worker.{family}.pids"] = 512
        settings[f"resources.per_worker.{family}.concurrency_cap"] = None
    return settings
