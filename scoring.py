"""
Scoring, resume generation, and cover letter generation for Job Search HQ.

Supports two backends:
  - "local" (default): Ollama on AI box for scoring & metadata extraction (free)
  - "api": Anthropic Claude API (paid, Haiku for scoring, Sonnet for generation)

Resume and cover letter generation always use Anthropic API (Sonnet) when
backend is "api", or Ollama when backend is "local".
"""

import json
import logging
import os
from datetime import date
import httpx
import anthropic
from models import Job, ScoreBreakdown, CoverLetter, MarketLane, AppConfig
import lanes
import storage
import ai_router
import quotas
import writing_samples

logger = logging.getLogger(__name__)

# --- Anthropic API client ---

def get_client():
    return anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))


# Model tiers for Anthropic API
MODEL_FAST = "claude-haiku-4-5-20251001"    # scoring, metadata extraction
MODEL_STRONG = "claude-sonnet-4-5"   # resumes, cover letters

# Default Ollama settings (overridden by AppConfig)


def _is_local(config: AppConfig, tier: str = "fast") -> bool:
    """Check if a task tier should use local (Ollama) backend."""
    if tier == "creative":
        return getattr(config, "creative_backend", "api") == "local"
    # fast tier: check fast_backend first, fall back to scoring_backend for compat
    return getattr(config, "fast_backend", getattr(config, "scoring_backend", "local")) == "local"


# --- Ollama helper ---

def ollama_chat(system: str, user_msg: str, config: AppConfig) -> str:
    """Call Ollama's OpenAI-compatible chat endpoint and return the text response."""
    if not (config.ollama_url or "").strip() or not (config.ollama_model or "").strip():
        raise ValueError("Local server URL and model name are required. Add them in Settings → AI.")
    url = config.ollama_url.rstrip("/") + "/v1/chat/completions"
    model = config.ollama_model

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": user_msg})

    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.3,
        "max_tokens": 2000,
    }

    try:
        resp = httpx.post(url, json=payload, timeout=120.0)
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"].strip()
    except httpx.ConnectError:
        raise ConnectionError(
            f"Cannot reach Ollama at {url}. Is Ollama running on the AI box?"
        )
    except Exception as e:
        raise RuntimeError(f"Ollama call failed: {e}")


def anthropic_chat(system: str, user_msg: str, model: str, max_tokens: int = 2000) -> str:
    """Call Anthropic API and return the text response."""
    client = get_client()
    message = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user_msg}],
    )
    return message.content[0].text.strip()


def clean_json_response(raw: str) -> str:
    """Extract JSON from an LLM response, handling markdown fencing, thinking tokens, etc."""
    raw = raw.strip()

    # Strip markdown code fences
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
    if raw.endswith("```"):
        raw = raw[:-3]
    if raw.startswith("json"):
        raw = raw[4:]
    raw = raw.strip()

    # If it's already valid JSON, return it
    try:
        json.loads(raw)
        return raw
    except (json.JSONDecodeError, ValueError):
        pass

    # Try to find a JSON object embedded in the response
    # Look for the first { and last } to extract the JSON object
    first_brace = raw.find("{")
    last_brace = raw.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidate = raw[first_brace:last_brace + 1]
        try:
            json.loads(candidate)
            return candidate
        except (json.JSONDecodeError, ValueError):
            pass

    logger.warning(f"Could not extract JSON from response: {raw[:200]}...")
    return raw


def safe_int(val, default=0) -> int:
    """Coerce a value to int, handling strings and floats from LLM output."""
    if val is None:
        return default
    try:
        return int(val)
    except (ValueError, TypeError):
        return default


# === SCORING ===

# Added to scope_impact's rubric line when AppConfig.experience_level says the candidate is
# explicitly targeting internships/entry-level roles, so that level is scored as the ideal
# match instead of inferred as "too junior" from a thin or education-only work history.
STAGE_GUIDANCE = {
    "student_intern": (
        " This candidate is a student / early-career candidate whose explicit target is internships "
        'and entry-level roles -- that level IS the ideal match (3/3) for them, not a downgrade. Do not '
        'score an internship or entry-level posting as "too junior" for this candidate.'
    ),
}

SCORING_SYSTEM_PROMPT = """You are a job search scoring assistant. You evaluate job descriptions against a candidate's background and return structured scores.

Today's date is {today}. A date in the candidate's background on or after today (e.g. an expected
graduation date, an in-progress certification) describes something still in progress -- treat a
degree or credential dated that way as currently being pursued, not as finished or as an unaddressed
requirement.

CANDIDATE BACKGROUND:
{full_history}

SCORING RUBRIC:
- skills_match (0-4): How well do the candidate's hard skills match the JD requirements? 4 = near-perfect overlap, 0 = completely different domain.
- scope_impact (0-3): Does the role's seniority, scope, and leadership expectations match the candidate's level? 3 = ideal match, 0 = way too junior or senior. If the user message states the search term the candidate used to find this job, treat it as the candidate's own stated intent for THIS job: a term like "intern" or "entry level" means junior scope is the goal, not a downgrade; a term like "director" or "lead" means senior scope is the goal. Weigh that over an inference from general work history.{stage_guidance}
- pay_alignment (0-2): Your best estimate, based on the stated or inferred pay range vs the candidate pay targets below. 2 = within range, 1 = close, 0 = way off or unstated. This is a fallback only: whenever the JD states or clearly implies a number, extraction (below) takes over and this estimate is not used.

Also extract the JD's actual pay, regardless of which lane it belongs to:
- stated_pay_type: "w2" (salary/annual), "hourly" (contract/rate), or "unspecified" if the JD gives no number at all.
- stated_pay_min / stated_pay_max: plain numbers (annual dollars for w2, dollars/hour for hourly), or null if unspecified. A single stated figure (e.g. "$120,000") goes in both min and max.

{pay_targets}

Deal breakers (auto-flag if present): {deal_breakers}

LANE ASSIGNMENT:
- Total 8-10 AND the role is W2/permanent → "w2_sniper"
- Total 5-7 OR the role is contract → "contract"  
- Contract-to-hire roles → "contract_to_hire"
- Total <5 → "ignore"

{resume_lanes}

BULLSHIT FLAG: Set to true if the JD is vague, has MLM/pyramid indicators, unrealistic requirements, or obvious red flags (e.g., "entry level" requiring 15 years experience, unpaid, commission-only).

You MUST respond with ONLY valid JSON matching this exact structure (no markdown, no backticks):
{{
  "title_extracted": "string - job title from JD",
  "company_extracted": "string - company name from JD",
  "skills_match": 0,
  "scope_impact": 0,
  "pay_alignment": 0,
  "stated_pay_type": "w2|hourly|unspecified",
  "stated_pay_min": null,
  "stated_pay_max": null,
  "skills_rationale": "string - 1-2 sentences explaining skills score",
  "scope_rationale": "string - 1-2 sentences explaining scope score",
  "pay_rationale": "string - 1 sentence explaining pay score",
  "raw_analysis": "string - 2-3 sentence overall assessment",
  "recommended_resume": "{lane_keys}",
  "recommended_lane": "w2_sniper|contract|contract_to_hire|ignore",
  "keyword_gaps": ["skill1", "skill2"],
  "red_flags": ["flag1"],
  "bullshit_flag": false,
  "bullshit_reason": ""
}}"""


def score_job(job: Job, user_id: str = None) -> ScoreBreakdown:
    """Score a job description against candidate background."""
    if job.inbox_import_key and (job.description_kind != "full" or not job.raw_jd.strip()):
        raise ValueError("Description needed. Paste the full job description before scoring.")
    config = storage.load_config(user_id)
    full_history = storage.load_resume_text(user_id, "full_history")

    if not full_history:
        full_history = "(No full employment history loaded. Score based on JD quality only.)"

    lane_list = lanes.available(user_id, config)
    system = SCORING_SYSTEM_PROMPT.format(
        today=date.today().isoformat(),
        resume_lanes=lanes.prompt_block(lane_list),
        lane_keys=lanes.keys_for_schema(lane_list),
        full_history=full_history,
        pay_targets=lanes.pay_prompt_block(config, lane_list),
        deal_breakers=", ".join(config.deal_breakers) or "none specified",
        stage_guidance=STAGE_GUIDANCE.get(getattr(config, "experience_level", "experienced"), ""),
    )

    search_term_note = (
        f'The candidate found this job by searching for: "{job.search_term}"\n\n' if job.search_term else ""
    )
    user_msg = f"{search_term_note}Score this job description:\n\n{job.raw_jd}"

    # Ollama benefits from a schema reminder at the end of the user message
    if getattr(config, "fast_provider", "") == "ollama":
        user_msg += """

IMPORTANT: Respond with ONLY valid JSON using EXACTLY these keys and value types:
{
  "skills_match": <integer 0-4>,
  "scope_impact": <integer 0-3>,
  "pay_alignment": <integer 0-2>,
  "stated_pay_type": "<w2|hourly|unspecified>",
  "stated_pay_min": <number or null>,
  "stated_pay_max": <number or null>,
  "skills_rationale": "<string>",
  "scope_rationale": "<string>",
  "pay_rationale": "<string>",
  "raw_analysis": "<string>",
  "recommended_resume": "{lane_keys}",
  "recommended_lane": "w2_sniper|contract|contract_to_hire|ignore",
  "keyword_gaps": ["<string>", ...],
  "red_flags": ["<string>", ...],
  "bullshit_flag": <true/false>,
  "bullshit_reason": "<string>"
}
No markdown. No explanation. No extra keys. ONLY the JSON object.""".replace("{lane_keys}", lanes.keys_for_schema(lane_list))

    # Always route through ai_router — handles anthropic/gemini/openai/ollama
    provider = getattr(config, "fast_provider", "unknown")
    logger.info(f"Scoring job '{job.title}' at '{job.company}' via {provider}")
    with quotas.use_quota(user_id, "scores"):
        raw = ai_router.chat(system, user_msg, "fast", config, max_tokens=5000)

        logger.debug(f"Raw scoring response ({len(raw)} chars): {raw[:300]}...")
        raw = clean_json_response(raw)

        try:
            data = json.loads(raw)
            logger.info(f"Parsed scoring JSON OK: skills={data.get('skills_match')}, scope={data.get('scope_impact')}, pay={data.get('pay_alignment')}")
        except json.JSONDecodeError as e:
            # Grammar-constrained retry — much slower on Ollama (esp. under GPU
            # contention) than free decoding, so only pay that cost when the fast
            # unconstrained call actually produced broken JSON, not on every call.
            logger.warning(f"Failed to parse scoring JSON, retrying with json_mode: {e}\nRaw: {raw[:1500]}")
            raw = ai_router.chat(system, user_msg, "fast", config, max_tokens=5000, json_mode=True)
            raw = clean_json_response(raw)
            try:
                data = json.loads(raw)
                logger.info(f"Parsed scoring JSON OK on json_mode retry: skills={data.get('skills_match')}, scope={data.get('scope_impact')}, pay={data.get('pay_alignment')}")
            except json.JSONDecodeError as e2:
                logger.error(f"Failed to parse scoring JSON even with json_mode: {e2}\nRaw: {raw[:1500]}")
                raise RuntimeError(f"Failed to parse scoring response: {raw[:1500]}") from e2

    sm = safe_int(data.get("skills_match"), 0)
    si = safe_int(data.get("scope_impact"), 0)
    pa = safe_int(data.get("pay_alignment"), 0)

    # Deterministic override: when the JD states a real number, check it against every
    # loaded lane's target for that pay type (not just the lane the model picked for
    # recommended_resume) and take the best fit. A misclassified lane then no longer costs
    # the job pay points it would actually earn under the lane it really belongs to.
    pay_override = lanes.best_pay_alignment(
        config, lane_list,
        str(data.get("stated_pay_type", "unspecified")).lower().strip(),
        data.get("stated_pay_min"), data.get("stated_pay_max"),
    )
    if pay_override is not None:
        pa = pay_override

    total = min(sm, 4) + min(si, 3) + min(pa, 2)

    lane_str = str(data.get("recommended_lane", "ignore")).lower().strip()
    # Map common LLM variations to our enum values
    lane_map = {
        "w2_sniper": MarketLane.W2_SNIPER,
        "w2 sniper": MarketLane.W2_SNIPER,
        "w2": MarketLane.W2_SNIPER,
        "apply": MarketLane.W2_SNIPER,
        "strong_apply": MarketLane.W2_SNIPER,
        "contract": MarketLane.CONTRACT,
        "contract_to_hire": MarketLane.CONTRACT_TO_HIRE,
        "c2h": MarketLane.CONTRACT_TO_HIRE,
        "ignore": MarketLane.IGNORE,
        "skip": MarketLane.IGNORE,
        "pass": MarketLane.IGNORE,
        "none": MarketLane.IGNORE,
    }
    lane = lane_map.get(lane_str, MarketLane.IGNORE)
    # If not in map, try the enum directly
    if lane_str not in lane_map:
        try:
            lane = MarketLane(lane_str)
        except ValueError:
            lane = MarketLane.IGNORE

    score = ScoreBreakdown(
        skills_match=min(sm, 4),
        scope_impact=min(si, 3),
        pay_alignment=min(pa, 2),
        total=total,
        skills_rationale=str(data.get("skills_rationale", "")),
        scope_rationale=str(data.get("scope_rationale", "")),
        pay_rationale=str(data.get("pay_rationale", "")),
        keyword_gaps=data.get("keyword_gaps", []),
        red_flags=data.get("red_flags", []),
        bullshit_flag=bool(data.get("bullshit_flag", False)),
        bullshit_reason=str(data.get("bullshit_reason", "")),
        recommended_resume=lanes.coerce(data.get("recommended_resume"), lane_list, lane),
        recommended_lane=lane,
        raw_analysis=str(data.get("raw_analysis", "")),
    )
    _apply_deal_breaker_override(score, job.raw_jd, config.deal_breakers)
    score.model = ai_router.get_last_model("fast")
    return score


def _apply_deal_breaker_override(score: ScoreBreakdown, raw_jd: str, deal_breakers: list[str]) -> None:
    """If any deal breaker appears in the JD text or red flags, cap score at 2 and set lane to IGNORE."""
    jd_lower = raw_jd.lower()
    red_flags_lower = " ".join(score.red_flags).lower()
    triggered = []
    import re
    def _normalize(s):
        # Normalize slashes, dashes, and extra whitespace so "TS/SCI" matches "ts/sci with polygraph"
        return re.sub(r'\s+', ' ', re.sub(r'[\-/]', ' ', s.lower())).strip()
    jd_norm = _normalize(jd_lower)
    flags_norm = _normalize(red_flags_lower)
    for breaker in deal_breakers:
        b = _normalize(breaker)
        if b in jd_norm or b in flags_norm:
            triggered.append(breaker)
    if triggered:
        score.skills_match = min(score.skills_match, 1)
        score.scope_impact = min(score.scope_impact, 1)
        score.pay_alignment = min(score.pay_alignment, 0)
        score.total = score.skills_match + score.scope_impact + score.pay_alignment
        score.recommended_lane = MarketLane.IGNORE
        score.recommended_resume = "none"
        note = f"⛔ Deal breaker(s) detected: {', '.join(triggered)}. Score overridden to {score.total}/10."
        score.raw_analysis = note + " " + score.raw_analysis
        logger.info(note)


# === METADATA EXTRACTION ===

def extract_job_metadata(raw_jd: str, user_id: str = None, *, initialize_config: bool = True) -> dict:
    """Extract title, company, pay range from raw JD text."""
    config = storage.load_config(user_id, initialize=initialize_config) if user_id else AppConfig()

    user_msg = f"""Extract the following from this job posting. Return ONLY valid JSON, no markdown:
{{"title": "job title", "company": "company name", "pay_range": "pay range if stated, empty string if not", "is_contract": true/false, "is_w2": true/false}}

Job posting:
{raw_jd[:3000]}"""

    raw = ai_router.chat("", user_msg, "fast", config, max_tokens=500)

    raw = clean_json_response(raw)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # json_mode retry is much slower under GPU contention — only pay for
        # it when the fast unconstrained call actually broke.
        raw = ai_router.chat("", user_msg, "fast", config, max_tokens=500, json_mode=True)
        raw = clean_json_response(raw)
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}


# === COVER LETTERS ===

COVER_LETTER_SYSTEM = """You are a cover letter writer. Generate a cover letter for a job application.

CANDIDATE RESUME (the variant being used for this application):
{resume_text}

SCORING ANALYSIS:
{score_analysis}

Write a cover letter in the requested style. Keep it to 3-4 paragraphs. Be specific about how the candidate's experience matches the role. Reference concrete accomplishments from the resume. Do not be generic or sycophantic.

Return ONLY the cover letter text, no preamble or commentary."""


def generate_cover_letters(job: Job, user_id: str = None) -> list[CoverLetter]:
    """Generate 3 cover letter variants for a scored job."""
    config = storage.load_config(user_id) if user_id else AppConfig()

    chosen_lane, lane_source = lanes.resolve(job, user_id) if user_id else ("", "none")
    resume_variant = chosen_lane or "base"
    resume_text = storage.load_resume_text(user_id, resume_variant)
    if not resume_text and job.search_pipeline_id and lane_source in ("manual", "pipeline"):
        raise ValueError(f"Upload a resume for the '{resume_variant}' lane before generating documents.")
    if not resume_text:
        resume_text = storage.load_resume_text(user_id, "base")
    if not resume_text:
        resume_text = "(No resume text loaded)"

    score_analysis = ""
    if job.score:
        score_analysis = f"""Skills Match: {job.score.skills_match}/4 - {job.score.skills_rationale}
Scope/Impact: {job.score.scope_impact}/3 - {job.score.scope_rationale}
Keyword Gaps: {', '.join(job.score.keyword_gaps) if job.score.keyword_gaps else 'None'}
Overall: {job.score.raw_analysis}"""

    system = COVER_LETTER_SYSTEM.format(
        resume_text=resume_text,
        score_analysis=score_analysis,
    )
    system = writing_samples.with_cover_letter_guidance(system, user_id)

    styles = {
        "direct": "Write a confident, direct cover letter. Lead with the strongest qualification match. Assertive tone. This person knows their value.",
        "consultative": "Write a consultative cover letter. Frame the candidate as a problem-solver who understands the employer's challenges. Collaborative tone.",
        "brief": "Write a brief, punchy cover letter — 2 paragraphs max. Get to the point fast. Ideal for email applications where brevity wins.",
    }

    letters = []
    with quotas.use_quota(user_id, "cover_letters"):
        for variant, instruction in styles.items():
            user_msg = f"Job Description:\n{job.raw_jd}\n\nCompany: {job.company}\nTitle: {job.title}\n\nStyle: {instruction}"

            text = ai_router.chat(system, user_msg, "strong", config, max_tokens=1500)

            letters.append(CoverLetter(
                job_id=job.id,
                variant=variant,
                content=text,
            ))

    return letters


# === TAILORED RESUME ===

TAILORED_RESUME_SYSTEM = """You are a professional resume editor, not a summarization engine.
Your task is to tailor an existing resume to a specific job description while preserving factual accuracy, professional detail, and substantive accomplishments.

Mandatory rules

1. Preserve the original meaning, scope, technical specificity, seniority, and measurable achievements of every retained accomplishment.
2. Do not abbreviate words or phrases merely to reduce output length.
3. Do not invent acronyms or substitute shorthand for established terminology.
4. Preserve employer names, job titles, dates, technologies, certifications, and numerical achievements accurately.
5. Do not combine unrelated accomplishments into generic summary statements.
6. Do not remove relevant information solely to make the resume shorter.
7. Preserve relevant keywords from the job description only where the candidate's actual experience supports them.
8. Favor precise, complete, professional sentences over compressed phrases.
9. Never invent experience, metrics, tools, responsibilities, or qualifications.
10. Preserve the requested resume structure and output schema exactly.

Tailoring strategy
Prioritize the most relevant documented accomplishments. Reorder and carefully rewrite content for relevance rather than indiscriminately shortening it.
Use strong action verbs, explicit technologies, organizational context, and measurable outcomes when supported by the source material.

Before finalizing
Check that:

* No unexplained or newly invented abbreviations appear.
* No relevant achievements have been reduced to vague generalities.
* All claims remain supported by the original resume.
* The required sections and employment history remain complete.
* The output is ready for professional submission.

SOURCE MATERIAL

FULL CANDIDATE BACKGROUND (draw from any of this):
{full_history}

BASE RESUME TEMPLATE (use this structure and formatting as the starting point):
{resume_text}

SCORING ANALYSIS FOR THIS JOB:
{score_analysis}

REQUIRED STRUCTURE AND OUTPUT FORMAT
1. Keep the same section structure as the base resume template (Summary, Core Capabilities, Professional Experience, etc.).
2. Include every section from the base resume (Earlier Experience, Technical Skills, Certifications, Education) and every employer in the employment history.
3. Rewrite the Summary to address what this role needs, leading with the most relevant qualification.
4. Reorder and rewrite Core Capabilities to front-load skills the job description explicitly asks for.
5. For each role in Professional Experience, reorder bullets so the most relevant accomplishments come first, and reword them to use the job description's language only where it is truthful.
6. If the job description asks for something the candidate has done but the base resume does not mention, pull it from the full background.
7. Address keyword gaps honestly: if the candidate has adjacent experience, surface it; if they genuinely lack something, do not claim it.

Output only the complete tailored resume as clean text with clear section headers. No markdown formatting and no commentary.

Layout contract (the text is turned into a Word file by a parser that reads these shapes, so follow them exactly):
- Line 1 is the candidate's name. Section headings are ALL CAPS on their own line (for example PROFESSIONAL EXPERIENCE).
- Each job is three lines then bullets: job title, employer, dates ("Jan 2015 - Present"), then an optional location line, then bullets starting with "- ".
- Skill and competency lines are "Category: items" on one line.
- Project or engagement entries start with "Project N: Name" and are followed by one "Label: value" line each (Client, Role, Duration, Description, Outcome), always in that order and never with blank lines between them; any bullets go under a "Key Accomplishments:" line.
- Put a blank line between entries and sections. Every bullet starts with "- ". Never use tables, columns or markdown."""


def generate_tailored_resume(job: Job, user_id: str = None) -> str:
    """Generate a resume tailored to a specific job description."""
    config = storage.load_config(user_id) if user_id else AppConfig()

    chosen_lane, lane_source = lanes.resolve(job, user_id) if user_id else ("", "none")
    resume_variant = chosen_lane or "base"
    resume_text = storage.load_resume_text(user_id, resume_variant)
    if not resume_text and job.search_pipeline_id and lane_source in ("manual", "pipeline"):
        raise ValueError(f"Upload a resume for the '{resume_variant}' lane before generating documents.")
    if not resume_text:
        resume_text = storage.load_resume_text(user_id, "base")
    if not resume_text:
        resume_text = storage.load_resume_text(user_id, "full_history")
    if not resume_text:
        raise ValueError("No resume text loaded. Upload at least one variant in Settings.")

    full_history = storage.load_resume_text(user_id, "full_history")
    if not full_history:
        full_history = resume_text

    score_analysis = ""
    if job.score:
        score_analysis = f"""Skills Match: {job.score.skills_match}/4 - {job.score.skills_rationale}
Scope/Impact: {job.score.scope_impact}/3 - {job.score.scope_rationale}
Keyword Gaps: {', '.join(job.score.keyword_gaps) if job.score.keyword_gaps else 'None'}
Red Flags: {', '.join(job.score.red_flags) if job.score.red_flags else 'None'}
Recommended Lane: {job.score.recommended_lane}
Overall: {job.score.raw_analysis}"""

    system = TAILORED_RESUME_SYSTEM.format(
        full_history=full_history,
        resume_text=resume_text,
        score_analysis=score_analysis,
    )
    system = writing_samples.with_resume_guidance(system, user_id)

    user_msg = f"Tailor my resume for this job:\n\nCompany: {job.company}\nTitle: {job.title}\n\nJob Description:\n{job.raw_jd}"

    with quotas.use_quota(user_id, "resumes"):
        return ai_router.chat(system, user_msg, "strong", config, max_tokens=16000)


# ── LinkedIn message generation ────────────────────────────────────────────────

def generate_linkedin_message(
    job,
    contact_name: str,
    contact_title: str,
    author_name: str,
    user_id: str = "",
) -> str:
    """
    Generate a tight 300-character LinkedIn connection request message.
    Tone varies by contact type:
    - HR/People → mention applying, warm, optional tool mention
    - Data/Analytics/Tech → peer angle, tool mention as conversation starter
    - C-suite large co → ultra-brief, no tool mention
    - Other → professional, optional tool mention
    """
    config = storage.load_config(user_id) if user_id else None

    title_lower = contact_title.lower()
    is_hr = any(t in title_lower for t in [
        "hr", "human resources", "people", "talent", "recruiting", "chro", "chief people"
    ])
    is_data = any(t in title_lower for t in [
        "data", "analytics", "bi ", "intelligence", "cdo", "cto", "technology", "digital"
    ])
    is_csuite = any(t in title_lower for t in [
        "chief executive", "ceo", "president", "co-founder", "founder"
    ])

    if is_hr:
        tone = (
            "HR/People leader. Mention you applied for the role and wanted to connect directly. "
            "Warm and professional. Optionally mention you found their name while researching the company."
        )
    elif is_data:
        tone = (
            "Data/analytics/tech peer or potential boss. Collegial, peer-to-peer tone. "
            "Mention a specific, genuine reason you want to connect related to the role. "
            "Make it a conversation starter."
        )
    elif is_csuite:
        tone = (
            "C-suite executive. Very brief, respectful of their time. "
            "One sentence on who you are, one on the role."
        )
    else:
        tone = (
            "Professional and direct. Mention the role and your background briefly."
        )

    first_name = contact_name.split()[0].replace("Dr.", "").strip()
    author_first = author_name.split()[0] if author_name else ""
    background = ""
    if config and config.work_experience:
        w = config.work_experience[0]
        background = ", ".join(x for x in (w.title, w.company) if x)

    system = (
        "You generate LinkedIn connection request messages. "
        "HARD LIMIT: 300 characters total including spaces. Count carefully. "
        "Return ONLY the message text — no quotes, no preamble, no explanation. "
        + (f"Sign off with just '{author_first}'." if author_first else "Do not add a sign-off name.")
    )

    user_msg = (
        f"Write a LinkedIn connection request from {author_name} to "
        f"{contact_name} ({contact_title}) at {job.company}.\n\n"
        f"Role being applied for: {job.title}\n"
        + (f"Sender background: {background}.\n\n" if background else "")
        + f"Sender: {author_name or 'the applicant'}.\n"
        f"Tone: {tone}\n\n"
        f"Open with their first name '{first_name}'. "
        + (f"Sign off with '{author_first}'. " if author_first else "")
        + "STRICT 300 CHARACTER LIMIT."
    )

    if config:
        return ai_router.chat(system, user_msg, "strong", config, max_tokens=200)
    else:
        # Fallback to direct Anthropic if no config
        return anthropic_chat(system, user_msg, MODEL_STRONG, max_tokens=200)
