"""Persistent per-adapter health tracking, freshness metrics, and health reporting."""

from __future__ import annotations

import json
import logging
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import storage
from ingestion.adapters import ADAPTER_REGISTRY, JOBSPY_BOARDS
from ingestion.base import parse_iso_datetime
from ingestion.models import AdapterHealthRecord, AdapterRunSummary, FailureCategory

logger = logging.getLogger(__name__)

_health_lock = threading.Lock()


def _health_path(user_id: str) -> Path:
    return storage.get_user_dir(user_id) / "ingestion_health.json"


def load_adapter_health(user_id: str) -> dict[str, AdapterHealthRecord]:
    """Load persisted per-adapter health records for one user."""
    path = _health_path(user_id)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text())
    except Exception:
        return {}
    out: dict[str, AdapterHealthRecord] = {}
    if isinstance(raw, dict):
        for name, val in raw.items():
            try:
                out[name] = AdapterHealthRecord(**val)
            except Exception:
                continue
    return out


def _save_adapter_health(user_id: str, records: dict[str, AdapterHealthRecord]) -> None:
    storage.ensure_user_dirs(user_id)
    payload = {name: rec.model_dump(mode="json") for name, rec in sorted(records.items())}
    storage._atomic_write(_health_path(user_id), json.dumps(payload, indent=2))


def _adapter_metadata(name: str, config: Any = None) -> tuple[str, str, bool, bool]:
    adapter = ADAPTER_REGISTRY.get(name)
    if adapter is not None:
        configured, _ = adapter.is_configured(config)
        return adapter.display_name, adapter.access_method, adapter.permitted, configured
    js = JOBSPY_BOARDS.get(name)
    if js is not None:
        return js["display_name"], js["access_method"], js["permitted"], True
    return name, "custom", True, True


def _derive_status(rec: AdapterHealthRecord) -> str:
    if not rec.configured:
        return "unconfigured"
    if rec.total_runs == 0:
        return "unknown"
    if rec.consecutive_failures == 0:
        return "healthy"
    if rec.last_failure_category == FailureCategory.ANTI_BOT_BLOCKED:
        return "blocked"
    if rec.last_failure_category == FailureCategory.AUTH_REQUIRED:
        return "unconfigured"
    return "degraded"


def record_adapter_run(
    user_id: str,
    summary: AdapterRunSummary,
    config: Any = None,
) -> AdapterHealthRecord:
    """Update persistent health metrics for one adapter after a search run."""
    with _health_lock:
        records = load_adapter_health(user_id)
        name = (summary.adapter or "unknown").strip().lower()
        display_name, access_method, permitted, configured = _adapter_metadata(name, config)
        rec = records.get(name) or AdapterHealthRecord(
            adapter=name,
            display_name=display_name,
            access_method=access_method,
            permitted=permitted,
            configured=configured,
        )
        rec.display_name = display_name
        rec.access_method = access_method
        rec.permitted = permitted
        rec.configured = configured
        rec.last_run_at = summary.ran_at

        prev_runs = rec.total_runs
        rec.total_runs += 1
        rec.total_fetched += summary.fetched
        rec.total_created += summary.created
        rec.total_duplicates += summary.skipped_duplicate
        denom = rec.total_created + rec.total_duplicates
        rec.duplicate_rate = round(rec.total_duplicates / denom, 4) if denom > 0 else 0.0
        rec.avg_duration_ms = int(
            ((rec.avg_duration_ms * prev_runs) + summary.duration_ms) / rec.total_runs
        )

        if summary.latest_job_posted_at and summary.latest_job_posted_at > rec.latest_job_posted_at:
            rec.latest_job_posted_at = summary.latest_job_posted_at

        if summary.ok:
            rec.total_successes += 1
            rec.consecutive_failures = 0
            rec.last_successful_run = summary.ran_at
            rec.last_failure_category = FailureCategory.NONE
            rec.last_error_message = ""
            rec.remediation = ""
        else:
            rec.total_failures += 1
            rec.consecutive_failures += 1
            rec.last_failure_at = summary.ran_at
            rec.last_failure_category = summary.failure_category
            rec.last_error_message = summary.error_message
            rec.remediation = summary.remediation

        rec.status = _derive_status(rec)
        records[name] = rec
        try:
            _save_adapter_health(user_id, records)
        except Exception as exc:
            logger.warning("Failed to persist ingestion health for %s/%s: %s", user_id, name, exc)
        return rec


def _compute_source_freshness(user_id: str, now: datetime) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    active_jobs = storage.load_all_jobs(user_id, include_archived=False, copy=False)
    archived_dir = storage.get_archive_dir(user_id)
    archived_count = sum(1 for _ in archived_dir.glob("*.json")) if archived_dir.exists() else 0
    dedup_index = storage.load_dedup_index(user_id)

    per_source_total: Counter[str] = Counter()
    per_source_24h: Counter[str] = Counter()
    per_source_7d: Counter[str] = Counter()
    per_source_30d: Counter[str] = Counter()
    per_source_thin: Counter[str] = Counter()
    per_source_latest: dict[str, datetime] = {}

    for job in active_jobs:
        src = (job.source or "(unknown)").strip()
        per_source_total[src] += 1
        if len((job.raw_jd or "").strip()) < 200:
            per_source_thin[src] += 1
        dt = parse_iso_datetime(job.created_at)
        if dt is not None:
            if src not in per_source_latest or dt > per_source_latest[src]:
                per_source_latest[src] = dt
            age_hours = (now - dt).total_seconds() / 3600.0
            if age_hours <= 24:
                per_source_24h[src] += 1
            if age_hours <= 168:
                per_source_7d[src] += 1
            if age_hours <= 720:
                per_source_30d[src] += 1

    freshness: dict[str, dict[str, Any]] = {}
    for src in sorted(per_source_total):
        latest = per_source_latest.get(src)
        hours_since = round((now - latest).total_seconds() / 3600.0, 2) if latest else None
        total = per_source_total[src]
        thin = per_source_thin[src]
        freshness[src] = {
            "active_jobs": total,
            "jobs_24h": per_source_24h[src],
            "jobs_7d": per_source_7d[src],
            "jobs_30d": per_source_30d[src],
            "thin_jd_count": thin,
            "thin_jd_rate": round(thin / total, 4) if total else 0.0,
            "last_job_created_at": latest.isoformat() if latest else None,
            "hours_since_last_job": hours_since,
        }

    total_stored = len(active_jobs) + archived_count
    dedup_stats = {
        "indexed_entries": len(dedup_index),
        "active_jobs": len(active_jobs),
        "archived_jobs": archived_count,
        "total_jobs": total_stored,
        "index_coverage_ratio": round(len(dedup_index) / total_stored, 4) if total_stored else 1.0,
    }
    return freshness, dedup_stats


def build_health_report(user_id: str, now: datetime | None = None) -> dict[str, Any]:
    """Build a complete ingestion health, freshness, and dedup observability report."""
    ref = now or datetime.now(timezone.utc)
    config = storage.load_config(user_id, initialize=False)
    persisted = load_adapter_health(user_id)

    all_names = list(dict.fromkeys([*ADAPTER_REGISTRY.keys(), *JOBSPY_BOARDS.keys(), *persisted.keys()]))
    adapters_out: dict[str, dict[str, Any]] = {}
    status_counts: Counter[str] = Counter()

    for name in all_names:
        display_name, access_method, permitted, configured = _adapter_metadata(name, config)
        rec = persisted.get(name)
        if rec is None:
            rec = AdapterHealthRecord(
                adapter=name,
                display_name=display_name,
                access_method=access_method,
                permitted=permitted,
                configured=configured,
                status="unconfigured" if not configured else "unknown",
            )
            if not configured and name in ADAPTER_REGISTRY:
                _, hint = ADAPTER_REGISTRY[name].is_configured(config)
                rec.remediation = hint
        else:
            rec = rec.model_copy(update={"configured": configured, "display_name": display_name, "access_method": access_method})
            rec.status = _derive_status(rec)
        status_counts[rec.status] += 1
        adapters_out[name] = rec.model_dump(mode="json")

    freshness, dedup_stats = _compute_source_freshness(user_id, ref)

    configured_sites = list(getattr(config, "scheduled_search_sites", []) or [])
    active_statuses = [adapters_out[s]["status"] for s in configured_sites if s in adapters_out]
    if any(st in ("blocked", "degraded") for st in active_statuses):
        overall = "degraded" if any(st == "healthy" for st in active_statuses) else "unhealthy"
    elif status_counts["healthy"] > 0:
        overall = "healthy"
    else:
        overall = "unknown"

    return {
        "overall_status": overall,
        "generated_at": ref.isoformat(),
        "configured_scheduled_sites": configured_sites,
        "summary": {
            "healthy": status_counts["healthy"],
            "degraded": status_counts["degraded"],
            "blocked": status_counts["blocked"],
            "unconfigured": status_counts["unconfigured"],
            "unknown": status_counts["unknown"],
        },
        "adapters": adapters_out,
        "freshness": freshness,
        "dedup": dedup_stats,
    }
