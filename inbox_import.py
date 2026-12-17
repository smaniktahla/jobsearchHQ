"""App-only Job Inbox write boundary. Author: Codex."""
import hashlib
import json
import re
from urllib.parse import urlsplit
from uuid import uuid4

from inbox_parser import safe_url
from models import Job, IntakeSource
import storage


def _review():
    return {"state": "review", "job_id": ""}


def import_candidate(user_id: str, candidate: dict, idempotency_key: str) -> dict:
    """Tenant, idempotency key and reviewed flag must come from the trusted application.

    Only copy approved fields. Keep mail links isolated from background fetchers.
    The saved Job carries its retry identity even if the index update is interrupted.
    """
    if not user_id or not idempotency_key:
        raise ValueError("Missing import identity")
    fields = {}
    for name, limit in (("title", 200), ("company", 200), ("requisition_id", 80),
                        ("url", 2048), ("description", 16000)):
        value = candidate.get(name, "")
        if not isinstance(value, str) or len(value) > limit:
            return _review()
        value = value.strip()
        if storage.sanitize_unicode(value) != value or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]", value):
            return _review()
        if name != "description" and re.search(r"^[=+@-]|[<>\r\n\t]", value):
            return _review()
        fields[name] = value

    title, company = fields["title"], fields["company"]
    url = safe_url(fields["url"])
    if not title or not company or (fields["url"] and not url):
        return _review()
    reviewed = candidate.get("reviewed") is True
    source = urlsplit(url).hostname or "email"
    if source == "www.linkedin.com":
        source = "linkedin"
    description = fields["description"]
    if not reviewed and (candidate.get("confidence") != "high" or source != "linkedin" or description):
        return _review()
    complete = bool(description) and candidate.get("complete") is True
    key = hashlib.sha256(idempotency_key.encode()).hexdigest()
    # Repeat forwards often have no listing URL. Match the same complete description
    # only, never collapse two short alerts solely by title and employer.
    fingerprint = ""
    if complete and not url and not fields["requisition_id"]:
        identity = [title.casefold(), company.casefold(), " ".join(description.split())]
        fingerprint = "inbox:" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    job = Job(id=uuid4().hex, title=title, company=company, inbox_url=url, source=source,
              intake_source=IntakeSource.EMAIL_FORWARD, inbox_import_key=key,
              intake_fingerprint=fingerprint,
              requisition_id=fields["requisition_id"], raw_jd=description if complete else "",
              description_kind="full" if complete else "snippet" if description else "none")
    entry = storage.dedup_entry(job)
    with storage.import_lock(user_id):
        index = storage.load_intake_dedup_index(user_id)
        for other in index:
            if other.get("inbox_import_key") == key:
                return {"state": "imported", "job_id": other["id"]}
        # Strong matches outrank title collisions, including archived jobs.
        for other in index:
            if fingerprint and fingerprint == other.get("intake_fingerprint"):
                return {"state": "duplicate", "job_id": other["id"]}
            if (entry["req_key"] and entry["req_key"] == other.get("req_key")) or (
                entry["url_key"] and entry["url_key"] in (other.get("url_key"), other.get("ats_key"))
            ):
                return {"state": "duplicate", "job_id": other["id"]}
        if not reviewed and any(other.get("title_key") == entry["title_key"] for other in index):
            return _review()
        storage.save_job(user_id, job)
        return {"state": "imported", "job_id": job.id}
