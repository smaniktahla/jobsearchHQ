"""Unified job ingestion adapter framework, permitted ATS/feed adapters, and health telemetry."""

from ingestion.adapters import (
    ADAPTER_REGISTRY,
    DEFAULT_ATS_BOARDS,
    JOBSPY_BOARDS,
    ArbeitnowAdapter,
    AshbyAdapter,
    GreenhouseAdapter,
    HimalayasAdapter,
    LeverAdapter,
    RemotiveAdapter,
    SerpApiGoogleJobsAdapter,
    USAJobsAdapter,
    fetch_single_ats_board,
    get_adapter,
    list_adapters,
    parse_ats_board_url,
)
from ingestion.base import SourceAdapter, import_normalized_jobs
from ingestion.health import build_health_report, load_adapter_health, record_adapter_run
from ingestion.http_client import classify_http_failure, classify_jobspy_issue, request_with_backoff
from ingestion.models import (
    AdapterError,
    AdapterHealthRecord,
    AdapterRunSummary,
    FailureCategory,
    NormalizedJob,
)

__all__ = [
    "ADAPTER_REGISTRY",
    "DEFAULT_ATS_BOARDS",
    "JOBSPY_BOARDS",
    "AdapterError",
    "AdapterHealthRecord",
    "AdapterRunSummary",
    "ArbeitnowAdapter",
    "AshbyAdapter",
    "FailureCategory",
    "GreenhouseAdapter",
    "HimalayasAdapter",
    "LeverAdapter",
    "NormalizedJob",
    "RemotiveAdapter",
    "SerpApiGoogleJobsAdapter",
    "SourceAdapter",
    "USAJobsAdapter",
    "build_health_report",
    "classify_http_failure",
    "classify_jobspy_issue",
    "fetch_single_ats_board",
    "get_adapter",
    "import_normalized_jobs",
    "list_adapters",
    "load_adapter_health",
    "parse_ats_board_url",
    "record_adapter_run",
    "request_with_backoff",
]
