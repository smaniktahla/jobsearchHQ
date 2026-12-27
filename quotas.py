"""
Per-user daily AI usage quotas and default provisioning for new/invited accounts.

Allows an admin to:
1. Pre-configure newly invited / signed-up users with a default AI provider
   (e.g. a shared local Ollama / OpenAI-compatible model) so testers can start
   immediately without creating external API keys.
2. Enforce daily caps on job scoring (manual + auto-scoring), tailored resumes,
   and cover letter generation (0 = unlimited). Limits are stored on each user's
   AppConfig and can only be edited by an admin.
"""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import auth
import storage
from models import AppConfig

QuotaKind = Literal["scores", "resumes", "cover_letters"]

LIMIT_FIELDS: dict[QuotaKind, str] = {
    "scores": "daily_score_limit",
    "resumes": "daily_resume_limit",
    "cover_letters": "daily_cover_letter_limit",
}

KIND_LABELS: dict[QuotaKind, str] = {
    "scores": "job scoring",
    "resumes": "tailored resume",
    "cover_letters": "cover letter",
}

VALID_PROVIDERS = ("ollama", "anthropic", "gemini", "openai")
MAX_LIMIT = 10000

DEFAULT_NEW_USER_DEFAULTS: dict = {
    "ai_enabled": False,
    "fast_provider": "ollama",
    "strong_provider": "ollama",
    "ollama_url": "",
    "ollama_model": "",
    "daily_score_limit": 0,
    "daily_resume_limit": 0,
    "daily_cover_letter_limit": 0,
}

_usage_lock = threading.RLock()


class QuotaExceededError(RuntimeError):
    """Raised when a user hits their daily cap for scoring, resumes, or cover letters."""

    def __init__(self, kind: QuotaKind, used: int, limit: int):
        self.kind = kind
        self.used = used
        self.limit = limit
        label = KIND_LABELS.get(kind, kind)
        super().__init__(
            f"Daily {label} limit reached ({used}/{limit} used today). "
            f"Limits reset tomorrow, or ask your administrator to adjust your cap."
        )


def _clamp_limit(val) -> int:
    try:
        n = int(val or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(n, MAX_LIMIT))


def get_new_user_defaults() -> dict:
    """Return the admin-configured AI & daily-limit defaults for new/invited accounts."""
    raw = (auth.load_system_config().get("new_user_defaults") or {})
    out = dict(DEFAULT_NEW_USER_DEFAULTS)
    if isinstance(raw, dict):
        out["ai_enabled"] = bool(raw.get("ai_enabled", False))
        fp = str(raw.get("fast_provider") or "ollama").strip().lower()
        sp = str(raw.get("strong_provider") or "ollama").strip().lower()
        out["fast_provider"] = fp if fp in VALID_PROVIDERS else "ollama"
        out["strong_provider"] = sp if sp in VALID_PROVIDERS else "ollama"
        out["ollama_url"] = str(raw.get("ollama_url") or "").strip()
        out["ollama_model"] = str(raw.get("ollama_model") or "").strip()
        out["daily_score_limit"] = _clamp_limit(raw.get("daily_score_limit", 0))
        out["daily_resume_limit"] = _clamp_limit(raw.get("daily_resume_limit", 0))
        out["daily_cover_letter_limit"] = _clamp_limit(raw.get("daily_cover_letter_limit", 0))
    return out


def save_new_user_defaults(updates: dict) -> dict:
    """Validate and persist new-user defaults into system_config.json."""
    fp = str(updates.get("fast_provider") or "ollama").strip().lower()
    sp = str(updates.get("strong_provider") or "ollama").strip().lower()
    if fp not in VALID_PROVIDERS:
        raise ValueError(f"Unsupported fast_provider: {fp}")
    if sp not in VALID_PROVIDERS:
        raise ValueError(f"Unsupported strong_provider: {sp}")

    ai_enabled = bool(updates.get("ai_enabled", False))
    ollama_url = str(updates.get("ollama_url") or "").strip()
    ollama_model = str(updates.get("ollama_model") or "").strip()
    if ai_enabled and (fp == "ollama" or sp == "ollama") and not ollama_url:
        raise ValueError("Enter a Local AI Server URL when pre-configuring Ollama for new users.")

    cleaned = {
        "ai_enabled": ai_enabled,
        "fast_provider": fp,
        "strong_provider": sp,
        "ollama_url": ollama_url,
        "ollama_model": ollama_model,
        "daily_score_limit": _clamp_limit(updates.get("daily_score_limit", 0)),
        "daily_resume_limit": _clamp_limit(updates.get("daily_resume_limit", 0)),
        "daily_cover_letter_limit": _clamp_limit(updates.get("daily_cover_letter_limit", 0)),
    }
    with auth.edit_system_config() as sys_cfg:
        sys_cfg["new_user_defaults"] = cleaned
    return cleaned


def provision_new_user(user_id: str, *, name: str = "", email: str = "") -> AppConfig:
    """Apply admin-configured AI & daily-limit defaults to a newly created non-admin user."""
    defaults = get_new_user_defaults()
    cfg = storage.load_config(user_id)
    changed = False

    if name and not cfg.author_name:
        cfg.author_name = name.strip()
        changed = True
    if email and not cfg.author_email:
        cfg.author_email = email.strip()
        changed = True

    for field in ("daily_score_limit", "daily_resume_limit", "daily_cover_letter_limit"):
        val = defaults[field]
        if getattr(cfg, field, 0) != val:
            setattr(cfg, field, val)
            changed = True

    if defaults["ai_enabled"]:
        cfg.fast_provider = defaults["fast_provider"]
        cfg.strong_provider = defaults["strong_provider"]
        if defaults["ollama_url"]:
            cfg.ollama_url = defaults["ollama_url"]
        if defaults["ollama_model"]:
            cfg.ollama_model = defaults["ollama_model"]
        changed = True

    if changed:
        storage.save_config(user_id, cfg)
    return cfg


def _today_str(config: AppConfig | None = None) -> str:
    tz_name = (getattr(config, "timezone", "") or "").strip()
    if tz_name:
        try:
            return datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")
        except Exception:
            pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _usage_path(user_id: str) -> Path:
    return storage.get_user_dir(user_id) / "daily_usage.json"


def _load_usage_raw(user_id: str, today: str) -> dict:
    path = _usage_path(user_id)
    if path.exists():
        try:
            data = json.loads(path.read_text())
            if isinstance(data, dict) and data.get("date") == today:
                return {
                    "date": today,
                    "scores": max(0, int(data.get("scores", 0))),
                    "resumes": max(0, int(data.get("resumes", 0))),
                    "cover_letters": max(0, int(data.get("cover_letters", 0))),
                }
        except Exception:
            pass
    return {"date": today, "scores": 0, "resumes": 0, "cover_letters": 0}


def _save_usage_raw(user_id: str, data: dict) -> None:
    path = _usage_path(user_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def get_usage(user_id: str, config: AppConfig | None = None) -> dict:
    """Return today's usage counts and configured limits for `user_id`."""
    cfg = config if config is not None else storage.load_config(user_id)
    today = _today_str(cfg)
    with _usage_lock:
        counts = _load_usage_raw(user_id, today)
    limits = {
        "scores": _clamp_limit(getattr(cfg, "daily_score_limit", 0)),
        "resumes": _clamp_limit(getattr(cfg, "daily_resume_limit", 0)),
        "cover_letters": _clamp_limit(getattr(cfg, "daily_cover_letter_limit", 0)),
    }
    return {
        "date": today,
        "scores": {"used": counts["scores"], "limit": limits["scores"]},
        "resumes": {"used": counts["resumes"], "limit": limits["resumes"]},
        "cover_letters": {"used": counts["cover_letters"], "limit": limits["cover_letters"]},
        "has_any_limit": any(v > 0 for v in limits.values()),
    }


def set_user_limits(
    user_id: str,
    *,
    daily_score_limit: int,
    daily_resume_limit: int,
    daily_cover_letter_limit: int,
) -> dict:
    cfg = storage.load_config(user_id)
    cfg.daily_score_limit = _clamp_limit(daily_score_limit)
    cfg.daily_resume_limit = _clamp_limit(daily_resume_limit)
    cfg.daily_cover_letter_limit = _clamp_limit(daily_cover_letter_limit)
    storage.save_config(user_id, cfg)
    return get_usage(user_id, cfg)


def apply_defaults_to_user(user_id: str, *, include_ai: bool = True, include_limits: bool = True) -> dict:
    defaults = get_new_user_defaults()
    cfg = storage.load_config(user_id)
    if include_limits:
        cfg.daily_score_limit = defaults["daily_score_limit"]
        cfg.daily_resume_limit = defaults["daily_resume_limit"]
        cfg.daily_cover_letter_limit = defaults["daily_cover_letter_limit"]
    if include_ai and defaults["ai_enabled"]:
        cfg.fast_provider = defaults["fast_provider"]
        cfg.strong_provider = defaults["strong_provider"]
        if defaults["ollama_url"]:
            cfg.ollama_url = defaults["ollama_url"]
        if defaults["ollama_model"]:
            cfg.ollama_model = defaults["ollama_model"]
    storage.save_config(user_id, cfg)
    return get_usage(user_id, cfg)


@contextmanager
def use_quota(user_id: str | None, kind: QuotaKind):
    """Reserve one daily quota unit before an LLM call; refund automatically on error."""
    if not user_id:
        yield
        return

    cfg = storage.load_config(user_id)
    today = _today_str(cfg)
    limit = _clamp_limit(getattr(cfg, LIMIT_FIELDS[kind], 0))

    with _usage_lock:
        counts = _load_usage_raw(user_id, today)
        if limit > 0 and counts[kind] >= limit:
            raise QuotaExceededError(kind, counts[kind], limit)
        counts[kind] += 1
        _save_usage_raw(user_id, counts)

    try:
        yield
    except Exception:
        with _usage_lock:
            counts = _load_usage_raw(user_id, today)
            counts[kind] = max(0, counts[kind] - 1)
            _save_usage_raw(user_id, counts)
        raise
    else:
        if auth.beta_review_enabled():
            import beta_insights
            beta_insights.record(user_id, unit=kind)
