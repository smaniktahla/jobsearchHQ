"""
Glassdoor URL scraper, liveness checker, and per-user session helper.

Direct HTML GETs to glassdoor.com return HTTP 403. This module queries
Glassdoor's GraphQL `jobView` endpoint via curl_cffi (Chrome TLS fingerprint)
and optionally attaches a user-supplied Glassdoor session cookie (from Settings)
for authenticated requests, falling back cleanly if the saved cookie expires.
"""

from __future__ import annotations

import json
import logging
import re
import shlex
from dataclasses import dataclass
from html import unescape
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests
from jobspy.glassdoor.constant import headers as GD_DEFAULT_HEADERS

logger = logging.getLogger(__name__)

LISTING_ID_RE = re.compile(r"^\d{6,20}$")
PATH_JL_RE = re.compile(r"(?:_JL|jobListingId=)(\d{6,20})", re.I)

GLASSDOOR_JOB_VIEW_QUERY = """
query JobDetails {
  j%s: jobView(listingId: %s, contextHolder: {queryString: "q", pageTypeEnum: SERP}) {
    header {
      employerNameFromSearch
      locationName
      locationType
      payCurrency
      payPeriod
      payPeriodAdjustedPay {
        p10
        p50
        p90
      }
      remoteWorkTypes
      salarySource
      ageInDays
      expired
      easyApply
      jobLink
    }
    job {
      jobTitleText
      listingId
      description
    }
    map {
      country
    }
  }
}
"""

GLASSDOOR_PING_QUERY = """
query JobSearchResultsQuery($keyword: String, $numJobsToShow: Int!) {
  jobListings(
    contextHolder: {
      searchParams: {
        keyword: $keyword,
        numPerPage: $numJobsToShow,
        pageNumber: 1,
        searchType: SR
      }
    }
  ) {
    jobListings {
      jobview {
        job {
          listingId
        }
      }
    }
  }
}
"""


@dataclass
class GlassdoorFetchResult:
    url: str
    listing_id: str = ""
    title: str = ""
    company: str = ""
    raw_jd: str = ""
    location: str = ""
    pay_range: str = ""
    status_code: int = 0
    html_length: int = 0
    expired: bool = False
    missing: bool = False
    used_cookie: bool = False
    auth_warning: str = ""
    extraction_method: str = "glassdoor_graphql"
    error: str = ""


def is_glassdoor_url(url: str) -> bool:
    host = (urlparse(url.strip()).hostname or "").lower()
    if not host:
        return False
    parts = host.split(".")
    return "glassdoor" in parts


def extract_listing_id(url: str) -> str:
    """Extract numeric Glassdoor job listing ID (jl / jobListingId / _JL<id>), else ''."""
    if not is_glassdoor_url(url):
        return ""
    parsed = urlparse(url.strip())
    qs = parse_qs(parsed.query)
    for param in ("jl", "jobListingId", "joblistingid"):
        for val in qs.get(param) or []:
            candidate = val.strip()
            if LISTING_ID_RE.match(candidate):
                return candidate
    match = PATH_JL_RE.search(parsed.path)
    if match and LISTING_ID_RE.match(match.group(1)):
        return match.group(1)
    return ""


def _base_host(url: str) -> str:
    host = (urlparse(url.strip()).hostname or "www.glassdoor.com").lower()
    if host.startswith("m.glassdoor."):
        host = "www." + host[2:]
    elif host.startswith("glassdoor."):
        host = "www." + host
    return host


def canonical_url(url: str, listing_id: str) -> str:
    return f"https://{_base_host(url)}/job-listing/j?jl={listing_id}"


def parse_session_input(raw: str) -> tuple[str, str]:
    """Parse a user-supplied Glassdoor session string into (cookie_header, csrf_token).

    Accepts:
    - Raw Cookie header value: `gdId=abc; JSESSIONID=xyz`
    - Prefixed header line: `Cookie: gdId=abc; JSESSIONID=xyz`
    - Browser DevTools `Copy as cURL` command (extracts `-H 'cookie: ...'`, `-b '...'`,
      and optional `-H 'gd-csrf-token: ...'`)
    - JSON object (`{"cookie": "...", "csrf_token": "..."}`) or cookie-exporter array
      (`[{"name": "...", "value": "..."}]`)
    """
    text = (raw or "").strip()
    if not text:
        return "", ""

    csrf_token = ""
    cookie_header = ""

    # 1. JSON payload (bookmarklet / cookie-exporter extension)
    if text.startswith("{") or text.startswith("["):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                cookie_header = str(data.get("cookie") or data.get("cookies") or "").strip()
                csrf_token = str(data.get("csrf_token") or data.get("gd-csrf-token") or "").strip()
            elif isinstance(data, list):
                pairs = []
                for item in data:
                    if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
                        pairs.append(f"{str(item['name']).strip()}={str(item['value']).strip()}")
                cookie_header = "; ".join(pairs)
        except Exception:
            pass

    # 2. Copy as cURL
    if not cookie_header and re.match(r"^curl(?:\.exe)?\s+", text, re.I):
        normalized = re.sub(r"\\\r?\n", " ", text)
        try:
            tokens = shlex.split(normalized)
        except ValueError:
            tokens = normalized.split()
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            if tok in ("-b", "--cookie") and nxt:
                cookie_header = nxt.strip()
                i += 2
                continue
            if tok in ("-H", "--header") and nxt:
                k, sep, v = nxt.partition(":")
                if sep:
                    kl = k.strip().lower()
                    if kl == "cookie":
                        cookie_header = v.strip()
                    elif kl == "gd-csrf-token":
                        csrf_token = v.strip()
                i += 2
                continue
            i += 1

    # 3. Raw Cookie header / multi-line headers
    if not cookie_header:
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            k, sep, v = stripped.partition(":")
            if sep and k.strip().lower() == "cookie":
                cookie_header = v.strip()
            elif sep and k.strip().lower() == "gd-csrf-token":
                csrf_token = v.strip()
        if not cookie_header:
            cookie_header = " ".join(line.strip() for line in text.splitlines() if line.strip())

    cookie_header = _sanitize_cookie_header(cookie_header)
    csrf_token = re.sub(r"[\r\n]+", "", csrf_token).strip()
    return cookie_header, csrf_token


def _sanitize_cookie_header(raw_cookie: str) -> str:
    pairs: list[str] = []
    seen: dict[str, int] = {}
    for part in raw_cookie.replace("\r", " ").replace("\n", " ").split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, _, val = part.partition("=")
        name = name.strip()
        val = val.strip()
        if not name or any(ch in name for ch in (" ", "\t", "\r", "\n")):
            continue
        if name in seen:
            pairs[seen[name]] = f"{name}={val}"
        else:
            seen[name] = len(pairs)
            pairs.append(f"{name}={val}")
    return "; ".join(pairs)


def cookie_summary(raw: str) -> dict:
    """Return safe metadata about a stored Glassdoor cookie without exposing values."""
    cookie_header, csrf_token = parse_session_input(raw)
    names = [p.partition("=")[0] for p in cookie_header.split("; ") if "=" in p]
    return {
        "configured": bool(names),
        "cookie_count": len(names),
        "cookie_names": names[:30],
        "has_csrf_token": bool(csrf_token),
    }


def _apply_cookies(session: cffi_requests.Session, cookie_header: str, host: str) -> None:
    if not cookie_header:
        return
    # Attach to the cookie jar so subsequent redirects/warmups merge cleanly,
    # and also send the exact Cookie header on GraphQL calls.
    domain = "." + host.lstrip("www.") if host.startswith("www.") else host
    for part in cookie_header.split(";"):
        if "=" not in part:
            continue
        name, _, val = part.partition("=")
        name = name.strip()
        val = val.strip()
        if name:
            session.cookies.set(name, val, domain=domain)


def _format_pay(header: dict | None) -> str:
    if not isinstance(header, dict):
        return ""
    pay = header.get("payPeriodAdjustedPay")
    if not isinstance(pay, dict):
        return ""
    p10 = pay.get("p10")
    p90 = pay.get("p90")
    p50 = pay.get("p50")
    if p10 is None and p90 is None and p50 is None:
        return ""

    period_map = {
        "ANNUAL": "/year",
        "HOURLY": "/hour",
        "MONTHLY": "/month",
        "WEEKLY": "/week",
        "DAILY": "/day",
    }
    suffix = period_map.get(str(header.get("payPeriod") or "").upper(), "")
    curr = str(header.get("payCurrency") or "USD").upper()
    prefix = "$" if curr == "USD" else f"{curr} "

    def _fmt(val) -> str:
        num = float(val)
        return f"{prefix}{num:,.0f}" if num >= 1000 or num.is_integer() else f"{prefix}{num:,.2f}"

    try:
        if p10 is not None and p90 is not None:
            return f"{_fmt(p10)} - {_fmt(p90)}{suffix}"
        if p50 is not None:
            return f"{_fmt(p50)}{suffix}"
        if p10 is not None:
            return f"From {_fmt(p10)}{suffix}"
        if p90 is not None:
            return f"Up to {_fmt(p90)}{suffix}"
    except (ValueError, TypeError):
        return ""
    return ""


def _guess_pay(text: str) -> str:
    match = re.search(r"\$\s?[0-9][0-9,]*(?:\.\d+)?\s*(?:[-–—]|to)\s*\$?\s?[0-9][0-9,]*(?:\.\d+)?", text)
    return match.group(0) if match else ""


def _new_session(csrf_token: str = "", cookie_header: str = "", host: str = "www.glassdoor.com") -> cffi_requests.Session:
    session = cffi_requests.Session(impersonate="chrome")
    hdrs = dict(GD_DEFAULT_HEADERS)
    if csrf_token:
        hdrs["gd-csrf-token"] = csrf_token
    session.headers.update(hdrs)
    if cookie_header:
        _apply_cookies(session, cookie_header, host)
    return session


def _warmup(session: cffi_requests.Session, base_url: str) -> None:
    session.get(
        f"{base_url}/autocomplete/location?locationTypeFilters=CITY&caller=jobs&term=Washington",
        timeout=15,
    )


def _post_graph(session: cffi_requests.Session, base_url: str, operation: str, query: str, variables: dict | None = None):
    return session.post(
        f"{base_url}/graph",
        json=[{"operationName": operation, "variables": variables or {}, "query": query}],
        timeout=20,
    )


def fetch_job(url: str, fallback_company: str = "", cookie_input: str = "") -> GlassdoorFetchResult:
    """Fetch a single Glassdoor job posting via Glassdoor's GraphQL `jobView` endpoint."""
    listing_id = extract_listing_id(url)
    if not listing_id:
        return GlassdoorFetchResult(
            url=url,
            error="No Glassdoor job listing ID (jl/jobListingId) found in URL",
        )

    host = _base_host(url)
    base_url = f"https://{host}"
    canon = canonical_url(url, listing_id)
    query = GLASSDOOR_JOB_VIEW_QUERY % (listing_id, listing_id)
    cookie_header, csrf_token = parse_session_input(cookie_input)

    used_cookie = False
    auth_warning = ""
    resp = None

    try:
        if cookie_header:
            session = _new_session(csrf_token=csrf_token, cookie_header=cookie_header, host=host)
            resp = _post_graph(session, base_url, "JobDetails", query)
            if resp.status_code in (401, 403):
                # Refresh baseline Cloudflare/Glassdoor edge cookies while keeping user session cookies.
                _warmup(session, base_url)
                resp = _post_graph(session, base_url, "JobDetails", query)
            if resp.status_code == 200:
                used_cookie = True
            else:
                auth_warning = f"Saved Glassdoor cookie returned HTTP {resp.status_code}; fell back to public GraphQL"
                logger.warning("Glassdoor authenticated fetch failed (%s), falling back to public session", resp.status_code)
                resp = None

        if resp is None:
            session = _new_session(host=host)
            _warmup(session, base_url)
            resp = _post_graph(session, base_url, "JobDetails", query)
    except Exception as e:
        return GlassdoorFetchResult(
            url=canon,
            listing_id=listing_id,
            used_cookie=used_cookie,
            auth_warning=auth_warning,
            error=str(e),
        )

    status_code = int(getattr(resp, "status_code", 0) or 0)
    if status_code != 200:
        return GlassdoorFetchResult(
            url=canon,
            listing_id=listing_id,
            status_code=status_code,
            used_cookie=used_cookie,
            auth_warning=auth_warning,
            error=f"Glassdoor GraphQL returned HTTP {status_code}",
        )

    try:
        raw_payload = resp.json()
        answer = raw_payload[0] if isinstance(raw_payload, list) and raw_payload else raw_payload
    except Exception as e:
        return GlassdoorFetchResult(
            url=canon,
            listing_id=listing_id,
            status_code=status_code,
            used_cookie=used_cookie,
            auth_warning=auth_warning,
            error=f"Invalid Glassdoor GraphQL response: {e}",
        )

    if isinstance(answer, dict) and answer.get("errors"):
        first_err = answer["errors"][0]
        msg = first_err.get("message", str(first_err)) if isinstance(first_err, dict) else str(first_err)
        return GlassdoorFetchResult(
            url=canon,
            listing_id=listing_id,
            status_code=status_code,
            used_cookie=used_cookie,
            auth_warning=auth_warning,
            error=f"Glassdoor GraphQL error: {msg}",
        )

    data = (answer.get("data") or {}) if isinstance(answer, dict) else {}
    jv = data.get(f"j{listing_id}")
    if not isinstance(jv, dict) or (not jv.get("job") and not jv.get("header")):
        return GlassdoorFetchResult(
            url=canon,
            listing_id=listing_id,
            status_code=status_code,
            missing=True,
            used_cookie=used_cookie,
            auth_warning=auth_warning,
            error="Glassdoor job listing was not found or has been removed",
        )

    header = jv.get("header") or {}
    job = jv.get("job") or {}
    expired = bool(header.get("expired"))

    desc_html = str(job.get("description") or "")
    body = BeautifulSoup(unescape(desc_html), "html.parser").get_text("\n", strip=True)
    body = re.sub(r"\n{3,}", "\n\n", body)

    title = str(job.get("jobTitleText") or "").strip()
    company = str(header.get("employerNameFromSearch") or "").strip() or fallback_company
    location = str(header.get("locationName") or "").strip()
    remote_types = header.get("remoteWorkTypes") or []
    is_remote = "WORK_FROM_HOME" in remote_types or location.lower() == "remote"
    if is_remote and "remote" not in location.lower():
        location = f"{location} (Remote)" if location else "Remote"

    pay_range = _format_pay(header) or _guess_pay(body)

    return GlassdoorFetchResult(
        url=canon,
        listing_id=listing_id,
        title=title[:200],
        company=company,
        raw_jd=body[:12000],
        location=location,
        pay_range=pay_range,
        status_code=status_code,
        html_length=len(desc_html),
        expired=expired,
        missing=False,
        used_cookie=used_cookie,
        auth_warning=auth_warning,
        extraction_method="glassdoor_graphql_auth" if used_cookie else "glassdoor_graphql",
    )


def test_session(cookie_input: str = "", host: str = "www.glassdoor.com") -> dict:
    """Verify Glassdoor GraphQL connectivity (and saved user cookie, if provided)."""
    base_url = f"https://{host}"
    cookie_header, csrf_token = parse_session_input(cookie_input)

    if cookie_input.strip() and not cookie_header:
        raise ValueError("Could not find any cookies in the pasted value. Paste a Cookie header or Copy-as-cURL command.")

    session = _new_session(csrf_token=csrf_token, cookie_header=cookie_header, host=host)
    if not cookie_header:
        _warmup(session, base_url)
    resp = _post_graph(
        session,
        base_url,
        "JobSearchResultsQuery",
        GLASSDOOR_PING_QUERY,
        {"keyword": "architect", "numJobsToShow": 1},
    )
    if cookie_header and resp.status_code in (401, 403):
        _warmup(session, base_url)
        resp = _post_graph(
            session,
            base_url,
            "JobSearchResultsQuery",
            GLASSDOOR_PING_QUERY,
            {"keyword": "architect", "numJobsToShow": 1},
        )

    if resp.status_code != 200:
        raise RuntimeError(f"Glassdoor returned HTTP {resp.status_code} — session cookie may be expired or blocked.")

    raw_payload = resp.json()
    answer = raw_payload[0] if isinstance(raw_payload, list) and raw_payload else raw_payload
    if isinstance(answer, dict) and answer.get("errors"):
        msg = answer["errors"][0].get("message", str(answer["errors"]))
        raise RuntimeError(f"Glassdoor GraphQL error: {msg}")

    listings = (((answer.get("data") or {}).get("jobListings") or {}).get("jobListings")) or []
    summary = cookie_summary(cookie_input)
    if cookie_header:
        return {
            "success": True,
            "authenticated": True,
            "cookie_count": summary["cookie_count"],
            "sample_count": len(listings),
            "message": f"Glassdoor session working ({summary['cookie_count']} cookie(s) accepted, GraphQL returned {len(listings)} sample listing).",
        }
    return {
        "success": True,
        "authenticated": False,
        "cookie_count": 0,
        "sample_count": len(listings),
        "message": f"Public Glassdoor GraphQL reachable ({len(listings)} sample listing). Save a user cookie above to authenticate requests.",
    }
