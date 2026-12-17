"""Extract structured work history, education, certifications, and languages from a
resume's raw text.

Used for the "baseline"/full_history resume variant: parses it into
WorkExperience/Education/Language records for the user's profile, so Settings doesn't
require re-typing employment history by hand. Scoring itself keeps reading the
full_history *text* directly (see scoring.py's CANDIDATE BACKGROUND) -- this
module only keeps the profile's structured fields in sync with whatever resume
the user treats as their source of truth.
"""

import json
import logging
from datetime import date

import ai_router
from models import AppConfig, Education, LANGUAGE_LEVELS, Language, WorkExperience
from scoring import clean_json_response

logger = logging.getLogger(__name__)

EXTRACTION_SYSTEM_PROMPT = """You extract structured work history, education, certifications, and languages from a resume's raw text. Be literal: pull only what the resume actually states, do not invent or infer employers, titles, dates, certifications, or languages that aren't there.

Today's date is {today}.

For each job in the WORK EXPERIENCE / EMPLOYMENT section, extract:
- title, company (full name as written), company_short (a short/common form of the company name, or the same as company if there isn't a shorter form), location
- start: "YYYY-MM" (best guess at the month if the resume only gives a year, e.g. "2020-01")
- end: "YYYY-MM", or null if the resume marks it as the candidate's current/present role
- current: true only for the candidate's present role
- description: the role's bullet points / responsibilities, joined as plain text with a newline between bullets

For EDUCATION, extract the single most advanced / most relevant degree:
- school, degree (e.g. "Bachelor of Science"), major
- completed: false if the listed date is on or after today, or the resume says "Expected"/"Anticipated"/"In Progress"; true otherwise
- grad_year: the 4-digit year

For CERTIFICATIONS, extract each one as a single string exactly as written (e.g. "AWS Certified Solutions Architect - Associate (2022)", "PMP"). An empty list if there's no certifications section.

For LANGUAGES, extract each one the resume lists as a spoken/written language (not a programming language). For each:
- language: the language's name
- speaking / reading / writing: one of {levels}. Use the resume's own wording if it gives a level (e.g. "fluent", "native", "conversational", "basic/beginner") mapped to the closest of those words for all three of speaking/reading/writing. If the resume just lists the language with no level at all, use "Proficient" for all three as a reasonable default -- do not leave them blank.

You MUST respond with ONLY valid JSON (no markdown, no backticks) matching exactly this structure:
{{
  "work_experience": [
    {{"title": "", "company": "", "company_short": "", "location": "", "start": "", "end": null, "current": false, "description": ""}}
  ],
  "education": {{"school": "", "degree": "", "major": "", "completed": true, "grad_year": ""}},
  "certifications": [""],
  "languages": [
    {{"language": "", "speaking": "Proficient", "reading": "Proficient", "writing": "Proficient"}}
  ]
}}
List work_experience most recent first. If a section has nothing to extract, use an empty list / blank fields -- never fabricate an entry."""


def extract_from_resume_text(resume_text: str, config: AppConfig) -> dict:
    """Parse resume_text into {"work_experience": [...], "education": {...},
    "certifications": [...], "languages": [...]}.

    Raises on an unusable response (bad JSON, provider error) -- callers must treat
    that as a failure and leave the existing profile untouched, never apply a partial
    or empty result as if it were a real extraction.
    """
    system = EXTRACTION_SYSTEM_PROMPT.format(today=date.today().isoformat(), levels=", ".join(LANGUAGE_LEVELS))
    user_msg = f"Resume text:\n\n{resume_text}"
    raw = ai_router.chat(system, user_msg, "fast", config, max_tokens=4000)
    raw = clean_json_response(raw)
    data = json.loads(raw)

    work_experience = []
    for w in data.get("work_experience", []) or []:
        entry = WorkExperience(
            title=str(w.get("title") or ""),
            company=str(w.get("company") or ""),
            company_short=str(w.get("company_short") or w.get("company") or ""),
            location=str(w.get("location") or ""),
            start=str(w.get("start") or ""),
            end=(str(w["end"]) if w.get("end") else None),
            current=bool(w.get("current", False)),
            description=str(w.get("description") or ""),
        )
        if entry.title or entry.company:
            work_experience.append(entry.model_dump())

    edu = data.get("education") or {}
    education = Education(
        school=str(edu.get("school") or ""),
        degree=str(edu.get("degree") or ""),
        major=str(edu.get("major") or ""),
        completed=bool(edu.get("completed", True)),
        grad_year=str(edu.get("grad_year") or ""),
    ).model_dump()

    certifications = [str(c).strip() for c in (data.get("certifications") or []) if str(c).strip()]

    def _level(v) -> str:
        v = str(v or "").strip()
        return v if v in LANGUAGE_LEVELS else "Proficient"

    languages = []
    for lang in data.get("languages", []) or []:
        name = str(lang.get("language") or "").strip()
        if not name:
            continue
        languages.append(Language(
            language=name,
            speaking=_level(lang.get("speaking")),
            reading=_level(lang.get("reading")),
            writing=_level(lang.get("writing")),
        ).model_dump())

    return {
        "work_experience": work_experience,
        "education": education,
        "certifications": certifications,
        "languages": languages,
    }
