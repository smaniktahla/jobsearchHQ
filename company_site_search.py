"""
Company career-site search.

This is intentionally separate from JobSpy because JobSpy only supports a fixed
set of aggregator boards. Company career pages vary wildly, so this module uses
best-effort discovery: known ATS URL normalization, JSON-LD JobPosting data,
and job-like links from the supplied site.
"""

import json
import logging
import re
from dataclasses import dataclass
from html import unescape
from urllib.parse import parse_qs, quote_plus, urlencode, urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel

import glassdoor_scraper
import scoring
import storage
from models import IntakeSource, Job, JobStatus, MarketLane

logger = logging.getLogger(__name__)

JOB_LINK_PATTERNS = (
    "job",
    "jobs",
    "career",
    "careers",
    "opening",
    "position",
    "requisition",
    "req",
    "apply",
)

NOISE_PATTERNS = (
    "privacy",
    "terms",
    "cookie",
    "login",
    "signin",
    "talentcommunity",
    "savedjobs",
    "profile",
)

JOB_PAGE_USER_AGENTS = (
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
    ),
    "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
    "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)",
)

REAL_JD_MARKERS = (
    "responsibilities",
    "basic qualifications",
    "preferred qualifications",
    "qualifications",
    "requirements",
    "salary compensation",
    "work location type",
    "clearance",
    "employment type",
)

INDEED_API_URL = "https://apis.indeed.com/graphql"
INDEED_JOB_KEY_RE = re.compile(r"^[a-zA-Z0-9_-]{6,64}$")
INDEED_JOB_DATA_QUERY = """
    query GetJobData {
        jobData(input: { jobKeys: [%s] }) {
            results {
                job {
                    key
                    title
                    sourceEmployerName
                    dateOnIndeed
                    description {
                        html
                    }
                    location {
                        countryCode
                        admin1Code
                        city
                    }
                    compensation {
                        estimated {
                            currencyCode
                            baseSalary {
                                unitOfWork
                                range {
                                    ... on Range { min max }
                                    ... on AtLeast { min }
                                    ... on AtMost { max }
                                    ... on Exactly { value }
                                }
                            }
                        }
                        baseSalary {
                            unitOfWork
                            range {
                                ... on Range { min max }
                                ... on AtLeast { min }
                                ... on AtMost { max }
                                ... on Exactly { value }
                            }
                        }
                        currencyCode
                    }
                    attributes {
                        key
                    }
                    employer {
                        name
                    }
                    recruit {
                        viewJobUrl
                    }
                }
            }
        }
    }
"""

STRUCTURED_JD_SECTIONS: tuple[tuple[str | None, tuple[str, ...]], ...] = (
    (None, (
        "description", "jobDescription", "job_description",
        "externalDescription", "fullDescription",
    )),
    ("Role Summary", (
        "businessSummary", "roleSummary", "jobSummary",
        "summary", "aboutTheRole", "aboutRole",
    )),
    ("Responsibilities", (
        "responsibilities", "jobResponsibilities", "duties", "whatYouWillDo",
    )),
    ("Qualifications", (
        "qualifications", "basicQualifications", "requiredQualifications",
        "minimumQualifications", "requirements", "jobRequirements", "skills",
    )),
    ("Preferred Qualifications", (
        "preferredQualifications", "desiredQualifications", "niceToHave",
    )),
    ("Compensation", (
        "compensation", "salaryDescription", "compensationDescription",
        "payTransparency", "benefits",
    )),
    ("Additional Information", (
        "compliance", "additionalInformation", "additionalInfo",
    )),
)


class CompanySiteRequest(BaseModel):
    company: str = ""
    url: str


@dataclass
class CandidateJob:
    url: str
    title: str = ""
    company: str = ""
    raw_jd: str = ""
    location: str = ""
    pay_range: str = ""
    extraction_method: str = ""


@dataclass
class FetchAttempt:
    user_agent: str
    status_code: int = 0
    html_length: int = 0
    has_jsonld: bool = False
    has_jobposting: bool = False
    has_unavailable: bool = False
    title: str = ""
    raw_jd_length: int = 0
    accepted: bool = False
    error: str = ""


def search_company_sites(
    sites: list[CompanySiteRequest],
    search_term: str,
    user_id: str,
    results_wanted: int = 25,
    auto_score: bool = False,
    skip_existing: bool = True,
    should_stop=None,
) -> dict:
    result = {"created": [], "skipped": [], "errors": [], "total_scraped": 0}
    dedup_index = storage.load_dedup_index(user_id) if skip_existing else []

    for site in sites:
        if should_stop is not None and should_stop():
            break
        try:
            created, skipped, errors, total = _search_one_site(
                site=site,
                search_term=search_term,
                user_id=user_id,
                results_wanted=results_wanted,
                auto_score=auto_score,
                skip_existing=skip_existing,
                dedup_index=dedup_index,
            )
            result["created"].extend(created)
            result["skipped"].extend(skipped)
            result["errors"].extend(errors)
            result["total_scraped"] += total
        except Exception as e:
            logger.error("Company site search failed for %s: %s", site.url, e, exc_info=True)
            result["errors"].append({
                "source": site.company or site.url,
                "error": str(e),
            })

    return result


def _search_one_site(
    site: CompanySiteRequest,
    search_term: str,
    user_id: str,
    results_wanted: int,
    auto_score: bool,
    skip_existing: bool,
    dedup_index: list[dict],
) -> tuple[list[dict], list[dict], list[dict], int]:
    created: list[dict] = []
    skipped: list[dict] = []
    errors: list[dict] = []
    company = site.company.strip() or _company_from_host(site.url)
    seed_urls = _seed_urls(site.url, search_term)

    with httpx.Client(follow_redirects=True, timeout=20, headers=_headers()) as client:
        candidate_urls: list[str] = []
        for seed in seed_urls:
            try:
                html = _fetch(client, seed)
                candidate_urls.extend(_extract_job_urls(seed, html))
                candidate_urls.extend(j.url for j in _extract_jsonld_jobs(seed, html))
            except Exception as e:
                errors.append({"source": company, "url": seed, "error": f"Discovery failed: {e}"})

        candidate_urls = _unique_same_site(candidate_urls, site.url)
        total_scraped = len(candidate_urls)

        for url in candidate_urls[: max(results_wanted * 3, results_wanted)]:
            if len(created) >= results_wanted:
                break
            try:
                job = _fetch_best_job_page(url, company)
                if not job.title and not job.raw_jd:
                    continue
                if not _matches_search(job, search_term):
                    continue

                existing = _find_existing(dedup_index, job.title, job.company, job.url) if skip_existing else None
                if existing:
                    skipped.append({
                        "id": existing["id"],
                        "title": job.title,
                        "company": job.company,
                        "reason": "duplicate",
                    })
                    continue

                saved = Job(
                    title=job.title,
                    company=job.company or company,
                    url=job.url,
                    source=f"company_site_{urlparse(site.url).netloc}",
                    intake_source=IntakeSource.API,
                    raw_jd=job.raw_jd,
                    pay_range=job.pay_range,
                    market_lane=MarketLane.CONTRACT,
                    search_term=search_term,
                    notes=" | ".join(p for p in [
                        "Source: company site",
                        f"Career site: {site.url}",
                        f"Location: {job.location}" if job.location else "",
                    ] if p),
                )

                existing = storage.insert_or_existing(user_id, saved, skip_existing=skip_existing)
                if existing:
                    skipped.append({"id": existing.id, "title": saved.title, "company": saved.company, "reason": "duplicate"})
                    continue
                dedup_index.append(storage.dedup_entry(saved))

                score_val = None
                if auto_score and len(saved.raw_jd) > 200:
                    try:
                        score_result = scoring.score_job(saved, user_id)
                        saved.set_model_score(score_result)
                        saved.update_status(JobStatus.SCORED)
                        if score_result.recommended_lane:
                            saved.market_lane = score_result.recommended_lane
                        storage.save_job(user_id, saved)
                        score_val = score_result.total
                    except Exception as e:
                        errors.append({
                            "title": saved.title,
                            "company": saved.company,
                            "error": f"scoring failed: {e}",
                        })

                created.append({
                    "id": saved.id,
                    "title": saved.title,
                    "company": saved.company,
                    "location": job.location,
                    "pay_range": saved.pay_range,
                    "source": "company_site",
                    "job_url": saved.url,
                    "has_description": len(saved.raw_jd) > 200,
                    "score": score_val,
                })
            except Exception as e:
                errors.append({"source": company, "url": url, "error": str(e)})

    return created, skipped, errors, total_scraped


def _find_existing(dedup_index: list[dict], title: str, company: str, url: str) -> dict | None:
    return storage.find_in_dedup_index(dedup_index, title, company, url)


def _headers(user_agent: str | None = None) -> dict[str, str]:
    return {
        "User-Agent": user_agent or JOB_PAGE_USER_AGENTS[0],
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }


def _fetch(client: httpx.Client, url: str) -> str:
    resp = client.get(url)
    resp.raise_for_status()
    return resp.text


def _fetch_best_job_page(url: str, fallback_company: str, glassdoor_cookie: str = "") -> CandidateJob:
    job, _attempts = _fetch_best_job_page_with_diagnostics(url, fallback_company, glassdoor_cookie=glassdoor_cookie)
    return job


def _extract_indeed_job_key(url: str) -> str:
    """Return the Indeed job key (jk/vjk) if url is an Indeed job URL, else ''."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if host != "indeed.com" and not host.endswith(".indeed.com"):
        return ""
    qs = parse_qs(parsed.query)
    for param in ("jk", "vjk"):
        vals = qs.get(param) or []
        for val in vals:
            candidate = val.strip()
            if INDEED_JOB_KEY_RE.match(candidate):
                return candidate
    return ""


def _indeed_country_locale(url: str) -> tuple[str, str]:
    """Map an Indeed host subdomain (e.g. www, uk, ca, de) to (country_code, locale)."""
    from jobspy.indeed.constant import country_codes, languages, subdomains

    host = (urlparse(url.strip()).hostname or "").lower()
    sub = host[:-len(".indeed.com")] if host.endswith(".indeed.com") else ""
    if sub in ("", "www", "m", "us"):
        return "US", "en-US"

    code = ""
    for country, sd in subdomains.items():
        if sd == sub:
            code = country_codes.get(country, "")
            break
    if not code:
        upper = sub.upper()
        if upper in country_codes.values():
            code = upper
    if not code:
        return "US", "en-US"
    lang = languages.get(code, "en")
    return code, f"{lang}-{code}"


def _indeed_canonical_url(url: str, jk: str) -> str:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "www.indeed.com").lower()
    if host in ("indeed.com", "m.indeed.com"):
        host = "www.indeed.com"
    return f"https://{host}/viewjob?jk={jk}"


def _format_indeed_compensation(comp: dict | None) -> str:
    if not isinstance(comp, dict):
        return ""
    base = comp.get("baseSalary")
    currency = comp.get("currencyCode")
    if not isinstance(base, dict):
        est = comp.get("estimated")
        if isinstance(est, dict):
            base = est.get("baseSalary")
            currency = currency or est.get("currencyCode")
    if not isinstance(base, dict):
        return ""
    rng = base.get("range")
    if not isinstance(rng, dict):
        return ""

    unit_map = {
        "YEAR": "/year",
        "HOUR": "/hour",
        "MONTH": "/month",
        "WEEK": "/week",
        "DAY": "/day",
    }
    suffix = unit_map.get(str(base.get("unitOfWork") or "").upper(), "")
    curr = str(currency or "USD").upper()
    prefix = "$" if curr == "USD" else f"{curr} "

    def _fmt(val) -> str:
        num = float(val)
        return f"{prefix}{num:,.0f}" if num >= 1000 or num.is_integer() else f"{prefix}{num:,.2f}"

    try:
        min_v = rng.get("min")
        max_v = rng.get("max")
        exact_v = rng.get("value")
        if min_v is not None and max_v is not None:
            return f"{_fmt(min_v)} - {_fmt(max_v)}{suffix}"
        if exact_v is not None:
            return f"{_fmt(exact_v)}{suffix}"
        if min_v is not None:
            return f"From {_fmt(min_v)}{suffix}"
        if max_v is not None:
            return f"Up to {_fmt(max_v)}{suffix}"
    except (ValueError, TypeError):
        return ""
    return ""


def _fetch_indeed_job_page(url: str, fallback_company: str) -> tuple[CandidateJob | None, FetchAttempt]:
    """Fetch a single Indeed job via Indeed's GraphQL API (direct HTML GETs return 403)."""
    from jobspy.indeed.constant import headers as indeed_headers, remote_key

    jk = _extract_indeed_job_key(url)
    attempt = FetchAttempt(user_agent="indeed_graphql")
    if not jk:
        attempt.error = "No Indeed job key (jk/vjk) found in URL"
        return None, attempt

    country_code, locale = _indeed_country_locale(url)
    req_headers = dict(indeed_headers)
    req_headers["indeed-co"] = country_code
    req_headers["indeed-locale"] = locale

    query = INDEED_JOB_DATA_QUERY % json.dumps(jk)
    try:
        with httpx.Client(follow_redirects=True, timeout=20, headers=req_headers) as client:
            resp = client.post(INDEED_API_URL, json={"query": query})
            attempt.status_code = resp.status_code
            resp.raise_for_status()
            payload = resp.json()
    except Exception as e:
        attempt.error = str(e)
        return None, attempt

    if payload.get("errors"):
        attempt.error = f"Indeed GraphQL error: {payload['errors'][0].get('message', payload['errors'])}"
        return None, attempt

    results = ((payload.get("data") or {}).get("jobData") or {}).get("results") or []
    raw_job = (results[0].get("job") if results and isinstance(results[0], dict) else None) or None
    if not isinstance(raw_job, dict):
        attempt.has_unavailable = True
        attempt.error = "Indeed job listing was not found or has expired"
        return None, attempt

    desc_html = str((raw_job.get("description") or {}).get("html") or "")
    attempt.html_length = len(desc_html)
    body = BeautifulSoup(unescape(desc_html), "html.parser").get_text("\n", strip=True)
    body = re.sub(r"\n{3,}", "\n\n", body)

    title = str(raw_job.get("title") or "").strip()
    employer = raw_job.get("employer") or {}
    company = (
        str(employer.get("name") or "").strip()
        or str(raw_job.get("sourceEmployerName") or "").strip()
        or fallback_company
    )

    loc = raw_job.get("location") or {}
    loc_parts = [str(loc.get(k) or "").strip() for k in ("city", "admin1Code", "countryCode")]
    location = ", ".join(p for p in loc_parts if p)
    attr_keys = {str(a.get("key") or "") for a in (raw_job.get("attributes") or []) if isinstance(a, dict)}
    if remote_key in attr_keys and "remote" not in location.lower():
        location = f"{location} (Remote)" if location else "Remote"

    pay_range = _format_indeed_compensation(raw_job.get("compensation")) or _guess_pay(body)
    attempt.title = title[:200]
    attempt.raw_jd_length = len(body)
    attempt.has_unavailable = _is_unavailable_text(body)

    job = CandidateJob(
        url=_indeed_canonical_url(url, jk),
        title=title[:200],
        company=company,
        raw_jd=body[:12000],
        location=location,
        pay_range=pay_range,
        extraction_method="indeed_graphql",
    )
    return job, attempt


def _fetch_best_job_page_with_diagnostics(
    url: str,
    fallback_company: str,
    glassdoor_cookie: str = "",
) -> tuple[CandidateJob, list[FetchAttempt]]:
    best: CandidateJob | None = None
    last_error: Exception | None = None
    attempts: list[FetchAttempt] = []

    if glassdoor_scraper.extract_listing_id(url):
        gd = glassdoor_scraper.fetch_job(url, fallback_company=fallback_company, cookie_input=glassdoor_cookie)
        gd_attempt = FetchAttempt(
            user_agent=gd.extraction_method,
            status_code=gd.status_code,
            html_length=gd.html_length,
            has_unavailable=gd.missing or gd.expired,
            title=gd.title,
            raw_jd_length=len(gd.raw_jd),
            error=gd.error or gd.auth_warning,
        )
        if gd.raw_jd and not gd.missing:
            gd_attempt.accepted = _has_real_job_description(gd.raw_jd) or bool(gd.raw_jd)
            attempts.append(gd_attempt)
            return CandidateJob(
                url=gd.url,
                title=gd.title,
                company=gd.company,
                raw_jd=gd.raw_jd,
                location=gd.location,
                pay_range=gd.pay_range,
                extraction_method=gd.extraction_method,
            ), attempts
        attempts.append(gd_attempt)
        if gd.missing or gd.expired:
            return CandidateJob(url=gd.url, company=fallback_company), attempts
        if gd.error:
            last_error = RuntimeError(gd.error)

    if _extract_indeed_job_key(url):
        indeed_job, indeed_attempt = _fetch_indeed_job_page(url, fallback_company)
        if indeed_job and indeed_job.raw_jd:
            indeed_attempt.accepted = _has_real_job_description(indeed_job.raw_jd)
            attempts.append(indeed_attempt)
            return indeed_job, attempts
        attempts.append(indeed_attempt)
        if indeed_attempt.has_unavailable:
            return CandidateJob(url=_indeed_canonical_url(url, _extract_indeed_job_key(url)), company=fallback_company), attempts
        if indeed_attempt.error:
            last_error = RuntimeError(indeed_attempt.error)

    for user_agent in JOB_PAGE_USER_AGENTS:
        attempt = FetchAttempt(user_agent=user_agent)
        try:
            with httpx.Client(follow_redirects=True, timeout=20, headers=_headers(user_agent)) as client:
                resp = client.get(url)
                attempt.status_code = resp.status_code
                resp.raise_for_status()
                html = resp.text
                attempt.html_length = len(html)
                lowered_html = html.lower()
                attempt.has_jsonld = "application/ld+json" in lowered_html
                attempt.has_jobposting = "jobposting" in lowered_html
                attempt.has_unavailable = _is_unavailable_text(html)
            job = _parse_job_page(url, html, fallback_company)
            attempt.title = job.title
            attempt.raw_jd_length = len(job.raw_jd)
            if _has_real_job_description(job.raw_jd):
                attempt.accepted = True
                attempts.append(attempt)
                return job, attempts
            if best is None or len(job.raw_jd) > len(best.raw_jd):
                best = job
        except Exception as e:
            last_error = e
            attempt.error = str(e)
            continue
        finally:
            if not attempts or attempts[-1] is not attempt:
                attempts.append(attempt)
    if best:
        return best, attempts
    if last_error:
        raise last_error
    return CandidateJob(url=url, company=fallback_company), attempts


def _seed_urls(url: str, search_term: str) -> list[str]:
    parsed = urlparse(url.strip())
    if not parsed.scheme:
        parsed = urlparse("https://" + url.strip())

    seeds = [_clean_tracking_url(urlunparse(parsed))]
    term_qs = quote_plus(search_term.strip())
    host_base = f"{parsed.scheme}://{parsed.netloc}"
    path_parts = [p for p in parsed.path.split("/") if p]

    if "phenom" in parsed.netloc or "careers." in parsed.netloc:
        locale_prefix = "/".join(path_parts[:2]) if len(path_parts) >= 2 else ""
        prefix = f"/{locale_prefix}" if locale_prefix else ""
        seeds.extend([
            f"{host_base}{prefix}/search-results?keywords={term_qs}",
            f"{host_base}{prefix}/search-results",
            f"{host_base}{prefix}/jobs?keywords={term_qs}",
        ])

    seeds.extend([
        f"{host_base}/careers?{urlencode({'keywords': search_term})}",
        f"{host_base}/jobs?{urlencode({'keywords': search_term})}",
        f"{host_base}/search-results?{urlencode({'keywords': search_term})}",
        f"{host_base}/careers",
        f"{host_base}/jobs",
    ])
    return list(dict.fromkeys(seeds))


def _clean_tracking_url(url: str) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    keep = {
        key: vals
        for key, vals in qs.items()
        if not key.lower().startswith("utm_") and key.lower() not in {"applychannel", "step", "stepname"}
    }
    return urlunparse(parsed._replace(query=urlencode(keep, doseq=True)))


def _extract_job_urls(base_url: str, html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    urls: list[str] = []

    for link in soup.find_all("a", href=True):
        href = link["href"].strip()
        absolute = _clean_tracking_url(urljoin(base_url, href))
        lowered = absolute.lower()
        if any(n in lowered for n in NOISE_PATTERNS):
            continue
        link_text = link.get_text(" ", strip=True).lower()
        if any(p in lowered or p in link_text for p in JOB_LINK_PATTERNS):
            urls.append(absolute)

    urls.extend(_extract_urls_from_text(base_url, html))
    return urls


def _extract_urls_from_text(base_url: str, text: str) -> list[str]:
    urls: list[str] = []
    for raw in re.findall(r'https?:\\?/\\?/[^"\\\']+', text):
        cleaned = raw.replace("\\/", "/")
        cleaned = unescape(cleaned).split("\\u0026")[0]
        if any(p in cleaned.lower() for p in JOB_LINK_PATTERNS):
            urls.append(_clean_tracking_url(urljoin(base_url, cleaned)))
    return urls


def _extract_jsonld_jobs(base_url: str, html: str) -> list[CandidateJob]:
    soup = BeautifulSoup(html, "html.parser")
    jobs: list[CandidateJob] = []
    for script in soup.find_all("script", type="application/ld+json"):
        payload = script.string or script.get_text()
        for item in _json_items(payload):
            if str(item.get("@type", "")).lower() != "jobposting":
                continue
            url = item.get("url") or base_url
            jobs.append(CandidateJob(
                url=_clean_tracking_url(urljoin(base_url, url)),
                title=str(item.get("title", "")).strip(),
                company=_org_name(item.get("hiringOrganization")),
                raw_jd=BeautifulSoup(unescape(str(item.get("description", ""))), "html.parser").get_text("\n", strip=True),
                location=_location_name(item.get("jobLocation")),
                pay_range=_pay_range(item),
            ))
    return jobs


def _json_items(payload: str) -> list[dict]:
    try:
        data = json.loads(payload)
    except Exception:
        return []
    queue = data if isinstance(data, list) else [data]
    items: list[dict] = []
    while queue:
        item = queue.pop(0)
        if isinstance(item, dict):
            items.append(item)
            graph = item.get("@graph")
            if isinstance(graph, list):
                queue.extend(graph)
        elif isinstance(item, list):
            queue.extend(item)
    return items


def _parse_job_page(url: str, html: str, fallback_company: str) -> CandidateJob:
    if "linkedin.com" in urlparse(url).netloc.lower():
        linkedin_job = _extract_linkedin_job(url, html, fallback_company)
        if linkedin_job and len(linkedin_job.raw_jd) > 200:
            return linkedin_job

    phenom_job = _extract_phenom_job(url, html, fallback_company)
    if phenom_job and len(phenom_job.raw_jd) > 200:
        if _has_jd_markers(phenom_job.raw_jd) or len(phenom_job.raw_jd) >= 1500:
            return phenom_job

    jsonld = _extract_jsonld_jobs(url, html)
    jsonld_job = jsonld[0] if jsonld and jsonld[0].raw_jd else None
    if jsonld_job:
        jsonld_job.extraction_method = "jsonld"
        if _has_jd_markers(jsonld_job.raw_jd) or len(jsonld_job.raw_jd) >= 1500:
            return jsonld_job

    structured_job = phenom_job if (phenom_job and len(phenom_job.raw_jd) > 200) else jsonld_job

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
        tag.decompose()

    title = _first_text(soup, ["h1", "[data-ph-at-id='job-title']", ".job-title", ".jobTitle"])
    if not title:
        meta_title = soup.find("meta", property="og:title") or soup.find("title")
        title = meta_title.get("content", "") if meta_title and meta_title.has_attr("content") else ""
        if not title and meta_title:
            title = meta_title.get_text(" ", strip=True)
    title = re.sub(r"\s+", " ", title).strip(" -|")

    text = soup.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    location = _guess_location(text)

    if structured_job:
        if _has_jd_markers(text) and len(text) > len(structured_job.raw_jd):
            return CandidateJob(
                url=structured_job.url or _clean_tracking_url(url),
                title=(structured_job.title or title)[:200],
                company=structured_job.company or fallback_company,
                raw_jd=text[:12000],
                location=structured_job.location or location,
                pay_range=structured_job.pay_range or _guess_pay(text),
                extraction_method="html_text",
            )
        return structured_job

    return CandidateJob(
        url=_clean_tracking_url(url),
        title=title[:200],
        company=fallback_company,
        raw_jd=text[:12000],
        location=location,
        pay_range=_guess_pay(text),
        extraction_method="html_text",
    )


def _extract_linkedin_job(url: str, html: str, fallback_company: str) -> CandidateJob | None:
    soup = BeautifulSoup(html, "html.parser")
    desc = soup.find(class_="description__text")
    if not desc:
        return None

    raw_jd = desc.get_text("\n", strip=True)
    raw_jd = re.sub(r"\n{3,}", "\n\n", raw_jd)

    title_tag = soup.find(class_="top-card-layout__title")
    title = title_tag.get_text(strip=True) if title_tag else ""

    org_tag = soup.find(class_="topcard__org-name-link")
    company = org_tag.get_text(strip=True) if org_tag else fallback_company

    loc_tag = soup.find(class_="topcard__flavor--bullet")
    location = loc_tag.get_text(strip=True) if loc_tag else ""

    return CandidateJob(
        url=_clean_tracking_url(url),
        title=title[:200],
        company=company,
        raw_jd=raw_jd[:12000],
        location=location,
        pay_range=_guess_pay(raw_jd),
        extraction_method="linkedin_dom",
    )


def _is_unavailable_text(text: str) -> bool:
    lowered = text.lower().replace("…", "...")
    return (
        "job you are trying to apply for is no longer available" in lowered
        or "the job you are trying to apply for is no longer available" in lowered
    )


def _has_jd_markers(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in REAL_JD_MARKERS)


def _has_real_job_description(text: str) -> bool:
    if len(text.strip()) < 300:
        return False
    if _is_unavailable_text(text):
        return _has_jd_markers(text)
    return True


def _extract_structured_jd_sections(item: dict) -> str:
    """Combine description and sibling structured sections (responsibilities, qualifications,
    compensation, etc.) from an embedded ATS/career-site JSON object without duplicating text."""
    sections: list[str] = []
    seen_norm: list[str] = []

    for heading, keys in STRUCTURED_JD_SECTIONS:
        for key in keys:
            raw_val = _pick_string(item, (key,))
            if not raw_val:
                continue
            plain = BeautifulSoup(unescape(raw_val), "html.parser").get_text("\n", strip=True)
            plain = re.sub(r"\n{3,}", "\n\n", plain).strip()
            if not plain:
                continue
            norm = re.sub(r"\s+", " ", plain).lower()
            if any(norm in prev for prev in seen_norm):
                continue
            seen_norm.append(norm)
            if heading and not norm.startswith(heading.lower()):
                sections.append(f"{heading}\n{plain}")
            else:
                sections.append(plain)

    return "\n\n".join(sections).strip()


def _compose_structured_location(item: dict) -> str:
    direct = _pick_string(item, ("location", "jobLocation", "cityStateCountry", "primaryLocation"))
    if direct:
        return direct
    city = _pick_string(item, ("primary_city", "city"))
    state = _pick_string(item, ("primary_state", "state"))
    country = _pick_string(item, ("primary_country", "country"))
    loc_type = _pick_string(item, ("location_type", "workSetup", "workLocationType"))
    base = ", ".join(p for p in (city, state, country) if p)
    if loc_type and loc_type.lower() not in base.lower():
        return f"{base} ({loc_type})" if base else loc_type
    return base


def _extract_phenom_job(url: str, html: str, fallback_company: str) -> CandidateJob | None:
    blobs = _extract_json_blobs(html)
    best_job: CandidateJob | None = None
    best_score: tuple[int, int] = (-1, -1)

    for blob in blobs:
        for item in _walk_json(blob):
            if not isinstance(item, dict):
                continue
            title = _pick_string(item, ("title", "jobTitle", "job_title", "requisitionTitle"))
            if not title:
                continue
            body = _extract_structured_jd_sections(item)
            if not body:
                continue
            if "no longer available" in body.lower() and len(body) < 500:
                continue

            job_id = _pick_string(item, ("jobId", "jobSeqNo", "reqId", "requisitionId", "ref", "clientid"))
            location = _compose_structured_location(item)
            category = _pick_string(item, ("category", "jobCategory", "jobFamily", "primary_category"))
            posted = _pick_string(item, ("postedDate", "datePosted", "jobPostedDate", "open_date"))
            company = _pick_string(item, ("company", "companyName", "company_name", "hiringOrganization")) or fallback_company
            pay_range = _pick_string(item, ("salary", "salaryRange", "payRange")) or _guess_pay(body)

            header_parts = [
                title,
                f"Company: {company}" if company else "",
                f"Job ID: {job_id}" if job_id else "",
                f"Location: {location}" if location else "",
                f"Category: {category}" if category else "",
                f"Posted: {posted}" if posted else "",
            ]
            header = "\n".join(p for p in header_parts if p)
            raw_jd = f"{header}\n\n{body}".strip()[:12000]

            candidate = CandidateJob(
                url=_clean_tracking_url(url),
                title=title.strip()[:200],
                company=company.strip(),
                raw_jd=raw_jd,
                location=location.strip(),
                pay_range=pay_range.strip(),
                extraction_method="phenom_json",
            )
            score = (1 if _has_jd_markers(body) else 0, len(body))
            if score > best_score:
                best_score = score
                best_job = candidate
    return best_job


def _extract_json_blobs(html: str) -> list:
    blobs = []
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script"):
        if str(script.get("type") or "").strip().lower() == "application/ld+json":
            continue
        text = script.string or script.get_text()
        lowered = (text or "").lower()
        if not text or not any(tok in lowered for tok in ("job", "requisition", "responsibilities", "qualifications")):
            continue
        for candidate in _balanced_json_candidates(text):
            try:
                blobs.append(json.loads(candidate))
            except Exception:
                continue
    return blobs


def _balanced_json_candidates(text: str) -> list[str]:
    candidates: list[str] = []
    starts = [m.start() for m in re.finditer(r"[\[{]", text)]
    for start in starts[:80]:
        opener = text[start]
        closer = "}" if opener == "{" else "]"
        depth = 0
        in_str = False
        escape = False
        for index in range(start, min(len(text), start + 250000)):
            ch = text[index]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    candidate = text[start:index + 1]
                    lowered = candidate.lower()
                    if any(tok in lowered for tok in ("job", "requisition", "responsibilities", "qualifications")):
                        candidates.append(candidate)
                    break
    return candidates


def _walk_json(value):
    queue = [value]
    while queue:
        current = queue.pop(0)
        yield current
        if isinstance(current, dict):
            queue.extend(current.values())
        elif isinstance(current, list):
            queue.extend(current)


def _pick_string(item: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            nested = _pick_string(value, ("name", "title", "value", "formatted"))
            if nested:
                return nested
        if isinstance(value, list):
            parts = []
            for part in value:
                if isinstance(part, str) and part.strip():
                    parts.append(part.strip())
                elif isinstance(part, dict):
                    nested = _pick_string(part, ("name", "title", "value", "formatted"))
                    if nested:
                        parts.append(nested)
            if parts:
                return ", ".join(parts)
    return ""


def _first_text(soup: BeautifulSoup, selectors: list[str]) -> str:
    for selector in selectors:
        node = soup.select_one(selector)
        if node:
            return node.get_text(" ", strip=True)
    return ""


def _matches_search(job: CandidateJob, search_term: str) -> bool:
    terms = [t.lower() for t in re.findall(r"[a-zA-Z0-9+#.]{3,}", search_term)]
    if not terms:
        return True
    haystack = f"{job.title}\n{job.raw_jd}".lower()
    return any(term in haystack for term in terms)


def _unique_same_site(urls: list[str], seed_url: str) -> list[str]:
    seed_host = urlparse(seed_url).netloc.lower()
    seen: set[str] = set()
    unique: list[str] = []
    for url in urls:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            continue
        if parsed.netloc.lower() != seed_host:
            continue
        cleaned = urlunparse(parsed._replace(fragment=""))
        key = cleaned.rstrip("/").lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(cleaned)
    return unique


def _company_from_host(url: str) -> str:
    host = urlparse(url if "://" in url else "https://" + url).netloc
    parts = [p for p in host.split(".") if p not in {"www", "careers", "jobs"}]
    return parts[0].replace("-", " ").title() if parts else host


def _org_name(value) -> str:
    if isinstance(value, dict):
        return str(value.get("name", "")).strip()
    return ""


def _location_name(value) -> str:
    if isinstance(value, list):
        return "; ".join(_location_name(v) for v in value if _location_name(v))
    if not isinstance(value, dict):
        return ""
    address = value.get("address")
    if isinstance(address, dict):
        return ", ".join(str(address.get(k, "")).strip() for k in (
            "addressLocality", "addressRegion", "addressCountry"
        ) if address.get(k))
    return str(value.get("name", "")).strip()


def _pay_range(item: dict) -> str:
    base = item.get("baseSalary")
    if not isinstance(base, dict):
        return ""
    value = base.get("value", {})
    if not isinstance(value, dict):
        return ""
    min_value = value.get("minValue")
    max_value = value.get("maxValue")
    unit = value.get("unitText", "")
    if min_value and max_value:
        suffix = f"/{unit.lower()}" if unit else ""
        return f"${float(min_value):,.0f} - ${float(max_value):,.0f}{suffix}"
    return ""


def _guess_location(text: str) -> str:
    for pattern in (r"Location\s*:\s*([^\n]+)", r"Job Location\s*:\s*([^\n]+)"):
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1).strip()[:120]
    return ""


def _guess_pay(text: str) -> str:
    match = re.search(r"\$\s?[0-9][0-9,]*(?:\.\d+)?\s*(?:[-–—]|to)\s*\$?\s?[0-9][0-9,]*(?:\.\d+)?", text)
    return match.group(0) if match else ""
