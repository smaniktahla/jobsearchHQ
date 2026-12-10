"""Polite HTTP client with backoff/retry for transient errors and deterministic failure classification.

Compliance policy: NEVER bypass CAPTCHA, JS challenges, Cloudflare interstitials,
or authentication walls. Anti-bot blocks and auth failures fail fast and are
classified cleanly for observability and operator remediation.
"""

from __future__ import annotations

import logging
import random
import re
import time
from typing import Any

import httpx

from ingestion.models import AdapterError, FailureCategory

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "JobSearchHQ/2.0 (permitted-public-api-client)"
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

ANTI_BOT_BODY_MARKERS = (
    "/httpservice/retry/enablejs",
    "unusual traffic from your computer network",
    "verify you are human",
    "attention required! | cloudflare",
    "cf-browser-verification",
    "challenge-platform",
    "g-recaptcha",
    "hcaptcha",
    "turnstile",
    "px-captcha",
    "datadome",
)


def looks_like_anti_bot(status_code: int, body: str = "", url: str = "") -> bool:
    """Detect CAPTCHA / JS challenge / WAF interstitials without attempting bypass."""
    lowered_body = (body or "")[:12000].lower()
    lowered_url = (url or "").lower()
    if "/sorry/" in lowered_url or "enablejs" in lowered_url:
        return True
    if any(marker in lowered_body for marker in ANTI_BOT_BODY_MARKERS):
        return True
    if status_code in (403, 503) and ("cloudflare" in lowered_body or "captcha" in lowered_body):
        return True
    return False


def classify_http_failure(
    source: str,
    status_code: int | None = None,
    body: str = "",
    url: str = "",
    exc: Exception | None = None,
) -> AdapterError:
    """Classify an HTTP status or transport exception into a deterministic FailureCategory."""
    if exc is not None:
        if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            return AdapterError(
                source=source,
                category=FailureCategory.NETWORK_TIMEOUT,
                message=f"Request timed out: {exc}",
                retryable=True,
                remediation="Transient timeout; retry on next scheduled run.",
            )
        if isinstance(exc, httpx.ConnectError):
            return AdapterError(
                source=source,
                category=FailureCategory.NETWORK_TIMEOUT,
                message=f"Connection error: {exc}",
                retryable=True,
                remediation="Verify outbound network connectivity and DNS resolution.",
            )
        if isinstance(exc, ValueError):
            return AdapterError(
                source=source,
                category=FailureCategory.PARSE_ERROR,
                message=f"Failed to parse upstream response: {exc}",
                retryable=False,
                remediation="Inspect upstream API response schema for changes.",
            )
        return AdapterError(
            source=source,
            category=FailureCategory.UNKNOWN,
            message=str(exc),
            retryable=False,
        )

    code = status_code or 0
    if looks_like_anti_bot(code, body, url):
        return AdapterError(
            source=source,
            category=FailureCategory.ANTI_BOT_BLOCKED,
            message=f"Blocked by anti-bot/JS challenge (HTTP {code})",
            http_status=code,
            retryable=False,
            remediation=(
                "Direct scraping is blocked by anti-bot verification. Do not bypass; "
                "use an authorized API (e.g. SerpApi, USAJOBS) or public ATS endpoints."
            ),
        )
    if code == 429:
        return AdapterError(
            source=source,
            category=FailureCategory.RATE_LIMITED,
            message="Rate limited by upstream (HTTP 429)",
            http_status=429,
            retryable=True,
            remediation="Back off request cadence or reduce results_wanted / frequency.",
        )
    if code in (401, 403):
        return AdapterError(
            source=source,
            category=FailureCategory.AUTH_REQUIRED,
            message=f"Authentication or access denied (HTTP {code})",
            http_status=code,
            retryable=False,
            remediation="Verify API credentials or switch to a permitted public endpoint.",
        )
    if code == 404:
        return AdapterError(
            source=source,
            category=FailureCategory.CONFIG_ERROR,
            message="Upstream board/endpoint not found (HTTP 404)",
            http_status=404,
            retryable=False,
            remediation="Verify the configured company board slug/token or endpoint URL.",
        )
    if code >= 500:
        return AdapterError(
            source=source,
            category=FailureCategory.UPSTREAM_ERROR,
            message=f"Upstream server error (HTTP {code})",
            http_status=code,
            retryable=True,
            remediation="Transient upstream 5xx; will retry automatically.",
        )
    return AdapterError(
        source=source,
        category=FailureCategory.UPSTREAM_ERROR,
        message=f"Unexpected HTTP {code}",
        http_status=code,
        retryable=False,
    )


def classify_jobspy_issue(site: str, message: str) -> AdapterError:
    """Map python-jobspy error/warning messages to structured FailureCategory + remediation."""
    site_l = (site or "").strip().lower()
    msg = (message or "").strip()
    lowered = msg.lower()

    m_code = re.search(r"status code\s+(\d{3})", lowered)
    http_status = int(m_code.group(1)) if m_code else None

    if site_l == "google" and (
        "no job data returned" in lowered
        or "enablejs" in lowered
        or "captcha" in lowered
        or "unusual traffic" in lowered
        or http_status in (403, 429, 503)
    ):
        return AdapterError(
            source=site_l,
            category=FailureCategory.ANTI_BOT_BLOCKED,
            message=msg or "no job data returned",
            http_status=http_status,
            retryable=False,
            remediation=(
                "Google Search (/search?udm=8) requires JS anti-bot verification and blocks direct scraping. "
                "Configure an authorized SerpApi key (SERPAPI_API_KEY or config.serpapi_api_key) to power "
                "Google Jobs via the official SerpApi REST API, or use public ATS adapters (greenhouse/lever/ashby)."
            ),
        )

    if http_status == 429 or "429" in lowered or "rate limit" in lowered or "throttled" in lowered:
        return AdapterError(
            source=site_l,
            category=FailureCategory.RATE_LIMITED,
            message=msg,
            http_status=429,
            retryable=True,
            remediation=(
                f"{site_l} rate-limited requests (HTTP 429). Reduce results_wanted, disable full-description "
                "bursts on guest endpoints, or rely on LinkedIn email alerts + public ATS adapters."
            ),
        )

    if (
        "blocked" in lowered
        or "captcha" in lowered
        or "cloudflare" in lowered
        or http_status in (307, 403)
    ):
        return AdapterError(
            source=site_l,
            category=FailureCategory.ANTI_BOT_BLOCKED,
            message=msg,
            http_status=http_status,
            retryable=False,
            remediation=(
                f"{site_l} rejected scraping (anti-bot/redirect). Do not bypass; use permitted public ATS "
                "boards (greenhouse/lever/ashby) or authorized job APIs."
            ),
        )

    if "timeout" in lowered or "timed out" in lowered or "connection" in lowered:
        return AdapterError(
            source=site_l,
            category=FailureCategory.NETWORK_TIMEOUT,
            message=msg,
            http_status=http_status,
            retryable=True,
            remediation="Transient network failure; retry on next scheduled run.",
        )

    if "api error" in lowered or (http_status is not None and http_status >= 500):
        return AdapterError(
            source=site_l,
            category=FailureCategory.UPSTREAM_ERROR,
            message=msg,
            http_status=http_status,
            retryable=True,
            remediation="Upstream API returned an error; retry later or inspect query parameters.",
        )

    if "isn't supported" in lowered or "ignoring it" in lowered:
        return AdapterError(
            source=site_l,
            category=FailureCategory.CONFIG_ERROR,
            message=msg,
            http_status=http_status,
            retryable=False,
            remediation=f"{site_l} ignores unsupported filter parameters; results are post-filtered locally.",
        )

    return AdapterError(
        source=site_l,
        category=FailureCategory.UNKNOWN,
        message=msg,
        http_status=http_status,
        retryable=False,
    )


def _retry_delay(attempt: int, base_delay: float, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            val = float(retry_after)
            if 0 < val <= 60:
                return val
        except ValueError:
            pass
    jitter = random.uniform(0.0, base_delay * 0.5)
    return min(30.0, base_delay * (2 ** attempt) + jitter)


def request_with_backoff(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    source: str,
    max_retries: int = 3,
    base_delay: float = 0.75,
    sleep_fn=time.sleep,
    **kwargs: Any,
) -> tuple[httpx.Response | None, AdapterError | None]:
    """Execute an HTTP request with exponential backoff for transient 429/5xx/network errors.

    Returns `(response, None)` on HTTP 2xx, or `(None, AdapterError)` on failure.
    Never retries anti-bot challenges, 401/403, or 404.
    """
    last_error: AdapterError | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = client.request(method, url, **kwargs)
        except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
            last_error = classify_http_failure(source, exc=exc)
            if attempt < max_retries:
                delay = _retry_delay(attempt, base_delay)
                logger.warning("[%s] Transient error (%s); retrying in %.2fs", source, exc, delay)
                sleep_fn(delay)
                continue
            return None, last_error
        except httpx.HTTPError as exc:
            return None, classify_http_failure(source, exc=exc)

        if 200 <= resp.status_code < 300:
            if looks_like_anti_bot(resp.status_code, resp.text, str(resp.url)):
                return None, classify_http_failure(
                    source, status_code=resp.status_code, body=resp.text, url=str(resp.url)
                )
            return resp, None

        err = classify_http_failure(
            source, status_code=resp.status_code, body=resp.text, url=str(resp.url)
        )
        last_error = err
        if (
            resp.status_code in RETRYABLE_STATUS_CODES
            and err.category != FailureCategory.ANTI_BOT_BLOCKED
            and attempt < max_retries
        ):
            delay = _retry_delay(attempt, base_delay, resp.headers.get("Retry-After"))
            logger.warning(
                "[%s] HTTP %s (attempt %d/%d); backing off %.2fs",
                source,
                resp.status_code,
                attempt + 1,
                max_retries + 1,
                delay,
            )
            sleep_fn(delay)
            continue
        return None, err

    return None, last_error or AdapterError(source=source, message="Request failed after retries")
