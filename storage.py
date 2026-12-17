import json
from account_store_lock import locked
import os
import re
import tempfile
import threading
from pathlib import Path
from models import Job, AppConfig

DATA_DIR = Path(os.environ.get("JSHQ_DATA_DIR", "/app/data"))
SYSTEM_CONFIG_PATH = DATA_DIR / "system_config.json"

_LONE_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def sanitize_unicode(value):
    """Strip unpaired UTF-16 surrogates from strings (recursively through
    dicts/lists). A valid surrogate pair from JSON (\\uD83D\\uDE00 etc.) is
    already combined into one real code point by the time json.loads hands
    it to us, so any surrogate code point left in a Python str is by
    definition unpaired/lone — safe to drop outright. Left uncaught, these
    make it into a saved job and then blow up UnicodeEncodeError the next
    time that string is encoded to UTF-8 (e.g. serializing an API response),
    which is what happened with a truncated LinkedIn JD containing styled
    Unicode text."""
    if isinstance(value, str):
        return _LONE_SURROGATE_RE.sub("", value)
    if isinstance(value, dict):
        return {k: sanitize_unicode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_unicode(v) for v in value]
    return value


# ── User-scoped directories ────────────────────────────────────────────────────

def get_user_dir(user_id: str) -> Path:
    return DATA_DIR / "users" / user_id


def ensure_user_dirs(user_id: str) -> None:
    base = get_user_dir(user_id)
    for sub in ("jobs", "jobs_archive", "resumes", "generated", "cover_letters"):
        (base / sub).mkdir(parents=True, exist_ok=True)


def get_archive_dir(user_id: str) -> Path:
    d = get_user_dir(user_id) / "jobs_archive"
    d.mkdir(parents=True, exist_ok=True)
    return d


def ensure_dirs() -> None:
    """Called at startup — just ensures the top-level data dir exists."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)


# ── Job persistence ────────────────────────────────────────────────────────────
#
# Active jobs live in jobs/, one file per job. Once a job is stale (old +
# terminal/low-scoring — see archiving.py), it's moved to jobs_archive/ so the
# hot paths (tracker view, dedup checks) stop paying to load and parse it.
# Archived jobs are never deleted outright: a small fingerprint of every job
# ever seen (active or archived) lives in the dedup index below, so scrapers
# never re-import something we already passed on.

job_activity_lock = threading.Lock()


def import_lock(user_id: str):
    """Serialize the final check + creation across local processes on a shared POSIX volume."""
    return locked(get_user_dir(user_id) / "job-import", job_activity_lock)


def insert_or_existing(user_id: str, job: Job, *, skip_existing: bool = True) -> Job | None:
    """Recheck after scraping/parsing. Never overwrite a concurrent import."""
    with import_lock(user_id):
        if skip_existing:
            match = find_in_dedup_index(
                load_intake_dedup_index(user_id), job.title, job.company, job.url,
                require_complete_title=True, ats_url=job.ats_url, requisition_id=job.requisition_id,
                intake_fingerprint=job.intake_fingerprint,
            )
            if match:
                existing = load_job(user_id, match["id"])
                if existing:
                    return existing
        save_job(user_id, job)
        return None


def save_job(user_id: str, job: Job) -> None:
    ensure_user_dirs(user_id)
    path = get_user_dir(user_id) / "jobs" / f"{job.id}.json"
    _write_job(user_id, job, path)


def save_job_activity(user_id: str, job: Job) -> None:
    """Update an existing job in place while holding job_activity_lock."""
    path = get_user_dir(user_id) / "jobs" / f"{job.id}.json"
    if not path.exists():
        path = get_archive_dir(user_id) / path.name
    _write_job(user_id, job, path)


def _write_job(user_id: str, job: Job, path: Path) -> None:
    job.user_id = user_id
    data = sanitize_unicode(job.model_dump())
    # Copy the sanitized values back onto the caller's job, as typed objects: model_dump()
    # flattens nested models (follow_up, score, ...) to dicts, and assigning those directly
    # left callers holding a Job whose follow_up/score were plain dicts, so the endpoint's
    # enrich_job(job) crashed right after the file was written.
    clean = Job(**data)
    for field in data:
        setattr(job, field, getattr(clean, field))
    path = get_user_dir(user_id) / "jobs" / f"{job.id}.json"
    archived = get_archive_dir(user_id) / f"{job.id}.json"
    if not path.exists() and archived.exists():
        # load_job falls back to the archive, so an edit to an archived job (a status change from a
        # rejection email, an agent log entry) must stay archived. Only unarchive_job() brings a job back.
        _atomic_write(archived, json.dumps(data, indent=2))
        update_dedup_index(user_id, job, archived=True)
        return
    _atomic_write(path, json.dumps(data, indent=2))
    update_dedup_index(user_id, job, archived=False)


def _atomic_write(path: Path, text: str) -> None:
    """Write via a temp file + rename, so a crash mid-write never leaves a truncated job file."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def load_job(user_id: str, job_id: str) -> Job | None:
    path = get_user_dir(user_id) / "jobs" / f"{job_id}.json"
    if not path.exists():
        path = get_archive_dir(user_id) / f"{job_id}.json"
    if not path.exists():
        return None
    return Job(**json.loads(path.read_text()))


# Parsed-job cache. Self-validating: every call re-stats the jobs dir (cheap) and
# re-parses only files whose (mtime, size) changed, so writes from any path —
# save_job, archive/unarchive, delete, other processes — are picked up with no
# explicit invalidation to forget.
_jobs_cache: dict[str, dict[str, tuple[tuple[int, int], Job]]] = {}
_jobs_cache_lock = threading.Lock()


def _scan_job_files(d: Path) -> dict[str, tuple[int, int]]:
    out = {}
    with os.scandir(d) as it:
        for e in it:
            if e.name.endswith(".json"):
                st = e.stat()
                out[e.name] = (st.st_mtime_ns, st.st_size)
    return out


def jobs_signature(user_id: str) -> tuple:
    """Cheap fingerprint of the active-jobs dir; changes whenever any job file does."""
    ensure_user_dirs(user_id)
    files = _scan_job_files(get_user_dir(user_id) / "jobs")
    return (len(files), max((v[0] for v in files.values()), default=0), sum(v[0] ^ v[1] for v in files.values()))


def _load_active_cached(user_id: str, copy: bool = True) -> list[Job]:
    d = get_user_dir(user_id) / "jobs"
    files = _scan_job_files(d)
    with _jobs_cache_lock:
        cache = _jobs_cache.setdefault(user_id, {})
        for name in [n for n in cache if n not in files]:
            del cache[name]
        for name, key in files.items():
            hit = cache.get(name)
            if hit and hit[0] == key:
                continue
            try:
                cache[name] = (key, Job(**json.loads((d / name).read_text())))
            except Exception:
                cache.pop(name, None)
        ordered = sorted(cache.items(), key=lambda kv: kv[1][0][0], reverse=True)
        # Deep copies: many callers mutate jobs (scoring loops etc.); never let
        # an unsaved mutation leak into the shared cache.
        if not copy:
            return [j for _, (_, j) in ordered]
        return [j.model_copy(deep=True) for _, (_, j) in ordered]


def load_all_jobs(user_id: str, include_archived: bool = False, copy: bool = True) -> list[Job]:
    """Load active jobs (the tracker/dashboard hot path). Pass include_archived=True
    only for views that specifically need archived jobs too (e.g. an Archive tab) —
    the whole point of archiving is to keep this off the common path."""
    ensure_user_dirs(user_id)
    if not include_archived:
        # copy=False: shared cache objects — strictly read-only callers only.
        return _load_active_cached(user_id, copy)
    entries = []
    for d in (get_user_dir(user_id) / "jobs", get_archive_dir(user_id)):
        for f in d.glob("*.json"):
            entries.append(f)
    entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    jobs = []
    for f in entries:
        try:
            jobs.append(Job(**json.loads(f.read_text())))
        except Exception:
            continue
    return jobs


def load_archived_jobs(user_id: str) -> list[Job]:
    d = get_archive_dir(user_id)
    jobs = []
    for f in sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            jobs.append(Job(**json.loads(f.read_text())))
        except Exception:
            continue
    return jobs


def archive_job(user_id: str, job_id: str) -> bool:
    """Move an active job to jobs_archive/. Keeps its dedup fingerprint."""
    with job_activity_lock:
        src = get_user_dir(user_id) / "jobs" / f"{job_id}.json"
        if not src.exists():
            return False
        dst = get_archive_dir(user_id) / f"{job_id}.json"
        src.rename(dst)
        try:
            job = Job(**json.loads(dst.read_text()))
            update_dedup_index(user_id, job, archived=True)
        except Exception:
            pass
        return True


def unarchive_job(user_id: str, job_id: str) -> bool:
    with job_activity_lock:
        src = get_archive_dir(user_id) / f"{job_id}.json"
        if not src.exists():
            return False
        dst = get_user_dir(user_id) / "jobs" / f"{job_id}.json"
        src.rename(dst)
        try:
            job = Job(**json.loads(dst.read_text()))
            update_dedup_index(user_id, job, archived=False)
        except Exception:
            pass
        return True


def delete_job(user_id: str, job_id: str) -> bool:
    with job_activity_lock:
        for base in (get_user_dir(user_id) / "jobs", get_archive_dir(user_id)):
            path = base / f"{job_id}.json"
            if path.exists():
                path.unlink()
                return True
        return False


# ── Dedup index ─────────────────────────────────────────────────────────────────
#
# A single small JSON file of {id, url_key, title_key, archived} per job ever
# seen. Scrapers and email/LinkedIn intake match against this instead of
# loading every full job record (which carries JD text, cover letters, agent
# logs, etc.) — the difference is what keeps a search with 2500+ jobs on file
# from opening 2500 files just to answer "have we seen this one?"

def _dedup_index_path(user_id: str) -> Path:
    return get_user_dir(user_id) / "dedup_index.json"


# Query parameters that only track where a click came from. Everything else is kept: many boards carry
# the posting identity in the query (Indeed ?jk=, LinkedIn ?currentJobId=, Greenhouse ?gh_jid=).
_TRACKING_PARAMS = {"trk", "trkinfo", "refid", "trackingid", "src", "source", "ref", "referrer", "gclid", "fbclid",
                    "mc_cid", "mc_eid", "lipi", "midtoken", "midsig", "eid", "originalsubdomain", "from", "alid", "ebp", "geoid"}


def _normalize_url(url: str) -> str:
    """Canonical form for duplicate detection: no scheme, no www., no fragment, no tracking parameters
    (utm_* and the list above), remaining parameters sorted. Idempotent, so already-normalized keys stay stable."""
    from urllib.parse import urlsplit, parse_qsl, urlencode
    u = (url or "").strip().lower()
    if not u:
        return ""
    if "://" not in u:
        u = "https://" + u
    try:
        parts = urlsplit(u)
    except ValueError:
        return (url or "").strip().rstrip("/").lower()
    host = parts.netloc[4:] if parts.netloc.startswith("www.") else parts.netloc
    query = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                   if not k.startswith("utm_") and k not in _TRACKING_PARAMS)
    # Alert links and board URLs often give the same listing different paths.
    if host == "linkedin.com" or host.endswith(".linkedin.com"):
        listing = re.fullmatch(r"/(?:comm/)?jobs/view/(?:[^/]+-)?([0-9]+)/?", parts.path)
        if listing:
            return "linkedin.com/jobs/view/" + listing[1]
    # Keep board identity stable across an alert and a previously saved posting
    # with different slug or query decoration. Leave unrelated URLs unchanged.
    if host in {"indeed.com", "glassdoor.com", "ziprecruiter.com"}:
        from inbox_parser import listing_key
        identity = listing_key("https://" + host + parts.path + "?" + parts.query)
        if isinstance(identity, tuple):
            return host + "/listing-id/" + identity[1]
    key = host + parts.path.rstrip("/")
    return key + ("?" + urlencode(query) if query else "")


def _normalize_requisition(company: str, requisition_id: str) -> str:
    req = re.sub(r"\s+", "", (requisition_id or "").lower())
    return f"{(company or '').strip().lower()}|{req}" if req and (company or "").strip() else ""


def _normalize_title_company(title: str, company: str) -> str:
    return f"{(title or '').strip().lower()}|{(company or '').strip().lower()}"


def dedup_entry(job: Job, archived: bool = False) -> dict:
    return {
        "id": job.id,
        "url_key": _normalize_url(job.url or job.inbox_url),
        "ats_key": _normalize_url(job.ats_url) if job.ats_url else "",
        "req_key": _normalize_requisition(job.company, job.requisition_id),
        "title_key": _normalize_title_company(job.title, job.company),
        "archived": archived,
        **({"inbox_import_key": job.inbox_import_key} if job.inbox_import_key else {}),
        **({"intake_fingerprint": job.intake_fingerprint} if job.intake_fingerprint else {}),
    }


def _load_dedup_raw(user_id: str) -> list[dict]:
    path = _dedup_index_path(user_id)
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text())
    except Exception:
        return []


def load_dedup_index(user_id: str) -> list[dict]:
    path = _dedup_index_path(user_id)
    if not path.exists():
        return []
    try:
        index = json.loads(path.read_text())
    except Exception:
        return []
    for e in index:   # entries written before URL canonicalization: compare in the current form
        for k in ("url_key", "ats_key"):
            if e.get(k):
                e[k] = _normalize_url(e[k])
    return index


def _save_dedup_index(user_id: str, index: list[dict]) -> None:
    ensure_user_dirs(user_id)
    _atomic_write(_dedup_index_path(user_id), json.dumps(index, indent=2))


def update_dedup_index(user_id: str, job: Job, archived: bool = False) -> None:
    index = _load_dedup_raw(user_id)
    index = [e for e in index if e.get("id") != job.id]
    index.append(dedup_entry(job, archived=archived))
    _save_dedup_index(user_id, index)


def load_intake_dedup_index(user_id: str) -> list[dict]:
    """Include older or partially indexed jobs without rewriting their index."""
    index = {entry["id"]: entry for entry in load_dedup_index(user_id)}
    result = {}
    for folder in ("jobs_archive", "jobs"):
        for path in (get_user_dir(user_id) / folder).glob("*.json"):
            entry = index.get(path.stem)
            if entry is None:
                try:
                    job = Job.model_validate_json(path.read_text())
                except (OSError, ValueError):
                    continue
                entry = dedup_entry(job, archived=folder == "jobs_archive")
            result[path.stem] = entry
    return list(result.values())


def find_in_dedup_index(
    index: list[dict], title: str, company: str, url: str, *,
    intake_fingerprint: str = "", require_complete_title: bool = False,
    ats_url: str = "", requisition_id: str = "",
) -> dict | None:
    """Match a candidate scrape result against a preloaded dedup index (by URL — listing or ATS link, either
    way round — then employer requisition id, then title+company). Callers loop many candidates per index
    load, so the index is passed in rather than reloaded per call."""
    urls = {k for k in (_normalize_url(url) if url else "", _normalize_url(ats_url) if ats_url else "") if k}
    req_key = _normalize_requisition(company, requisition_id)
    title_key = ""
    if not require_complete_title or (title.strip() and company.strip()):
        title_key = _normalize_title_company(title, company)
    for e in index:
        if urls and (e.get("url_key") in urls or e.get("ats_key") in urls):
            return e
        if req_key and e.get("req_key") == req_key:
            return e
        if title_key and e.get("title_key") == title_key and not (
            req_key and e.get("req_key") and e["req_key"] != req_key
        ):
            return e
        if intake_fingerprint and e.get("intake_fingerprint") == intake_fingerprint:
            return e
    return None


# ── Per-user config ────────────────────────────────────────────────────────────

def load_config(user_id: str, *, initialize: bool = True) -> AppConfig:
    path = get_user_dir(user_id) / "config.json"
    if path.exists():
        try:
            return AppConfig(**json.loads(path.read_text()))
        except Exception:
            pass
    config = AppConfig(onboarding_completed=False)
    if not initialize:
        return config
    save_config(user_id, config)
    # Brand-new account: start with the bundled ATS resume template (deleting it later sticks,
    # since this branch only runs when no config file exists yet).
    import resume_template
    resume_template.install_default_template(user_id)
    return config


def save_config(user_id: str, config: AppConfig) -> None:
    ensure_user_dirs(user_id)
    path = get_user_dir(user_id) / "config.json"
    path.write_text(json.dumps(config.model_dump(), indent=2))


# ── Per-user resumes ───────────────────────────────────────────────────────────

def load_resume_text(user_id: str, variant: str) -> str:
    path = get_user_dir(user_id) / "resumes" / f"{variant}.txt"
    if path.exists():
        return path.read_text()
    return ""


def save_resume_text(user_id: str, variant: str, content: str) -> None:
    ensure_user_dirs(user_id)
    path = get_user_dir(user_id) / "resumes" / f"{variant}.txt"
    path.write_text(content)


def delete_resume_text(user_id: str, variant: str) -> bool:
    """Remove a stored resume variant (text and original file). Returns False if there was nothing to delete."""
    path = get_user_dir(user_id) / "resumes" / f"{variant}.txt"
    had_original = delete_resume_original(user_id, variant)
    if not path.exists():
        return had_original
    path.unlink()
    return True


# The original uploaded .docx, kept so it can be downloaded again. Only present when the
# variant was last set by a .docx upload; pasting new text removes it (it would no longer match).

def _resume_original_paths(user_id: str, variant: str) -> tuple[Path, Path]:
    base = get_user_dir(user_id) / "resumes"
    return base / f"{variant}.original.docx", base / f"{variant}.original.json"


def save_resume_original(user_id: str, variant: str, data: bytes, filename: str) -> None:
    ensure_user_dirs(user_id)
    docx_path, meta_path = _resume_original_paths(user_id, variant)
    docx_path.write_bytes(data)
    meta_path.write_text(json.dumps({"filename": Path(filename).name}))


def load_resume_original(user_id: str, variant: str) -> tuple[Path, str] | None:
    """(path, original filename) of the stored upload, or None."""
    docx_path, meta_path = _resume_original_paths(user_id, variant)
    if not docx_path.exists():
        return None
    name = f"{variant}.docx"
    try:
        name = json.loads(meta_path.read_text()).get("filename") or name
    except Exception:
        pass
    return docx_path, name


def delete_resume_original(user_id: str, variant: str) -> bool:
    docx_path, meta_path = _resume_original_paths(user_id, variant)
    existed = docx_path.exists()
    docx_path.unlink(missing_ok=True)
    meta_path.unlink(missing_ok=True)
    return existed


# ── Generated document paths ───────────────────────────────────────────────────

def get_generated_dir(user_id: str) -> Path:
    d = get_user_dir(user_id) / "generated"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_cover_letter_dir(user_id: str, job_id: str) -> Path:
    d = get_user_dir(user_id) / "cover_letters" / job_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def list_cover_letter_files(user_id: str, job_id: str) -> list[dict]:
    d = get_user_dir(user_id) / "cover_letters" / job_id
    if not d.exists():
        return []
    return [
        {"filename": f.name, "path": str(f), "size": f.stat().st_size}
        for f in sorted(d.glob("*.docx"))
    ]


# ── System config (OIDC, session secret) ──────────────────────────────────────
# Thin wrappers — auth.py owns the full implementation;
# these exist so other modules can import from storage without circular imports.

def load_system_config() -> dict:
    if SYSTEM_CONFIG_PATH.exists():
        try:
            return json.loads(SYSTEM_CONFIG_PATH.read_text())
        except Exception:
            return {}
    return {}


def save_system_config(config: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SYSTEM_CONFIG_PATH.write_text(json.dumps(config, indent=2))
