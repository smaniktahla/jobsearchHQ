"""
Pluggable intake module for job postings.

Each intake source implements the IntakeHandler protocol:
  - parse(raw_input) -> dict with keys: raw_jd, title, company, source, url, pay_range

To add a new intake source:
1. Create a class implementing parse()
2. Register it in INTAKE_HANDLERS
"""

from abc import ABC, abstractmethod
from typing import Optional
import httpx
from bs4 import BeautifulSoup

import company_site_search
import glassdoor_scraper
import storage
from storage import sanitize_unicode


class IntakeHandler(ABC):
    """Base class for all intake handlers."""

    @abstractmethod
    def parse(self, raw_input: str) -> dict:
        """Parse raw input into structured job data.
        Returns dict with: raw_jd, title, company, source, url, pay_range
        """
        pass


class ManualPasteHandler(IntakeHandler):
    """User pastes raw JD text directly."""

    def parse(self, raw_input: str) -> dict:
        return {
            "raw_jd": raw_input.strip(),
            "title": "",
            "company": "",
            "source": "manual_paste",
            "url": "",
            "pay_range": "",
        }


class URLScrapeHandler(IntakeHandler):
    """Scrape a job posting from a URL."""

    def parse(self, raw_input: str, glassdoor_cookie: str = "") -> dict:
        url = raw_input.strip()
        try:
            parsed_job = company_site_search._fetch_best_job_page(
                url,
                company_site_search._company_from_host(url),
                glassdoor_cookie=glassdoor_cookie,
            )
            if parsed_job and parsed_job.raw_jd and (
                company_site_search._has_real_job_description(parsed_job.raw_jd)
                or parsed_job.extraction_method in ("indeed_graphql", "glassdoor_graphql", "glassdoor_graphql_auth")
            ):
                return {
                    "raw_jd": parsed_job.raw_jd,
                    "title": parsed_job.title,
                    "company": parsed_job.company,
                    "source": "url_scrape",
                    "url": parsed_job.url or url,
                    "pay_range": parsed_job.pay_range,
                }
            if company_site_search._extract_indeed_job_key(url):
                raise RuntimeError(
                    "Indeed job listing was not found or has expired (or returned no job description)."
                )
            if glassdoor_scraper.extract_listing_id(url):
                raise RuntimeError(
                    "Glassdoor job listing was not found or has expired (or returned no job description)."
                )

            resp = httpx.get(url, follow_redirects=True, timeout=15,
                             headers=company_site_search._headers())
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            # Remove script/style
            for tag in soup(["script", "style", "nav", "footer", "header"]):
                tag.decompose()

            text = soup.get_text(separator="\n", strip=True)
            # Strip any unpaired surrogates before truncating (styled/emoji
            # Unicode near the cut boundary can otherwise leave a lone
            # surrogate that later fails to encode to UTF-8)
            text = sanitize_unicode(text)[:8000]

            title_tag = soup.find("title")
            title = title_tag.get_text(strip=True) if title_tag else ""

            if _is_unavailable_placeholder(text):
                raise RuntimeError(
                    "The career site returned an unavailable-job placeholder to the scraper, "
                    "with no extractable JobPosting data. Try Search Boards company-site search, "
                    "or use the scraper diagnostics endpoint to inspect what the container received."
                )

            return {
                "raw_jd": text,
                "title": title,
                "company": "",
                "source": "url_scrape",
                "url": url,
                "pay_range": "",
            }
        except Exception as e:
            return {
                "raw_jd": f"(Failed to scrape URL: {e})",
                "title": "",
                "company": "",
                "source": "url_scrape",
                "url": url,
                "pay_range": "",
            }


class EmailForwardHandler(IntakeHandler):
    """Parse a forwarded email body containing a job posting.
    
    Future: integrate with Gmail API to poll a label.
    For now, accepts the email body text.
    """

    def parse(self, raw_input: str) -> dict:
        # Strip common email forwarding artifacts
        lines = raw_input.strip().split("\n")
        cleaned = []
        skip_headers = True
        for line in lines:
            # Skip forwarded email headers
            if skip_headers and any(line.startswith(h) for h in 
                ["From:", "To:", "Subject:", "Date:", "Sent:", "------"]):
                continue
            skip_headers = False
            cleaned.append(line)

        return {
            "raw_jd": "\n".join(cleaned).strip(),
            "title": "",
            "company": "",
            "source": "email_forward",
            "url": "",
            "pay_range": "",
        }


# Registry of available handlers
INTAKE_HANDLERS: dict[str, IntakeHandler] = {
    "manual_paste": ManualPasteHandler(),
    "url_scrape": URLScrapeHandler(),
    "email_forward": EmailForwardHandler(),
}


def process_intake(source: str, raw_input: str, user_id: str = "") -> dict:
    """Process input through the appropriate handler."""
    handler = INTAKE_HANDLERS.get(source, INTAKE_HANDLERS["manual_paste"])
    if source == "url_scrape" and isinstance(handler, URLScrapeHandler):
        gd_cookie = ""
        if user_id and glassdoor_scraper.is_glassdoor_url(raw_input):
            try:
                gd_cookie = storage.load_config(user_id).glassdoor_cookie
            except Exception:
                gd_cookie = ""
        return handler.parse(raw_input, glassdoor_cookie=gd_cookie)
    return handler.parse(raw_input)


def _is_unavailable_placeholder(text: str) -> bool:
    lowered = text.lower()
    unavailable = (
        "job you are trying to apply for is no longer available" in lowered
        or "job you are trying to apply for is no longer available" in lowered.replace("…", "...")
    )
    return unavailable and len(text.strip()) < 2500
