"""Google Gemini CLI / Cloud Code Assist subscription: per-family quota buckets
from ``POST https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuota``.

OAuth sign-ins (``gemini-subscription`` / ``google-gemini-cli``) return a
``buckets[]`` array whose entries carry ``modelId``, optional ``tokenType``
(``REQUESTS`` / ``TOKENS``), ``remainingFraction`` in ``[0, 1]``, and
``resetTime`` (ISO-8601). Full buckets omit ``remainingAmount`` and report
``remainingFraction: 1``. When ``project`` is not yet known in env or the
adapter's cache, ``discover_request`` first calls ``v1internal:loadCodeAssist``.
Refusals (401) mark nothing on the credential.
"""
from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timezone
from typing import Any, Optional

from openprogram.models.providers.adapters.google_gemini_cli.google_gemini_cli import (
    _GEMINI_CLI_HEADERS,
    _cached_project_ids,
)

from ..quota import SOURCE_ENDPOINT, STATUS_EXHAUSTED, QuotaLimit
from . import number

PROVIDERS = ("gemini-subscription", "google-gemini-cli")
VERIFIED = True
REFUSAL_IS_THE_KEYS = False
ENDPOINT = "POST https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuota"
SHAPE_FROM = "Gemini CLI / Cloud Code Assist v1internal:retrieveUserQuota"
DEFAULT_BASE = "https://cloudcode-pa.googleapis.com"

_FAMILY_ORDER = {"pro": 0, "flash": 1, "flash_lite": 2}


def _cache_key(cred: Any) -> str:
    account = getattr(cred, "account", "") or ""
    if account:
        return account
    token = getattr(cred, "token", "") or ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16] if token else ""


def _project_id(cred: Any) -> str:
    env_project = os.environ.get("GOOGLE_CLOUD_PROJECT") or ""
    if env_project:
        return env_project
    key = _cache_key(cred)
    return _cached_project_ids.get(key, "") if key else ""


def _headers(cred: Any) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {cred.token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        **_GEMINI_CLI_HEADERS,
    }


def _base(cred: Any) -> str:
    return (getattr(cred, "base_url", None) or DEFAULT_BASE).rstrip("/")


def discover_request(cred: Any) -> Optional[tuple[str, dict, Optional[str], dict]]:
    """Fetch ``cloudaicompanionProject`` via ``loadCodeAssist`` when not cached."""
    if _project_id(cred):
        return None
    base = _base(cred)
    body = {
        "metadata": {
            "ideType": "IDE_UNSPECIFIED",
            "platform": "PLATFORM_UNSPECIFIED",
            "pluginType": "GEMINI",
        }
    }
    return f"{base}/v1internal:loadCodeAssist", _headers(cred), base, body


def parse_discover(payload: Any, cred: Any) -> None:
    if not isinstance(payload, dict):
        return
    project = str(payload.get("cloudaicompanionProject") or "").strip()
    key = _cache_key(cred)
    if project and key:
        _cached_project_ids[key] = project


def request(cred: Any) -> tuple[str, dict, Optional[str], dict]:
    base = _base(cred)
    project = _project_id(cred)
    body: dict[str, Any] = {"project": project} if project else {}
    return f"{base}/v1internal:retrieveUserQuota", _headers(cred), base, body


def _parse_reset_time(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if value > 0 else None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _family_for_model(model_id: str) -> tuple[str, str]:
    lowered = model_id.lower()
    if "flash-lite" in lowered or "flash_lite" in lowered:
        return "flash_lite", "Flash Lite"
    if "flash" in lowered:
        return "flash", "Flash"
    if "pro" in lowered:
        return "pro", "Pro"
    slug = re.sub(r"[^a-z0-9]+", "_", lowered).strip("_") or "model"
    return slug, model_id


def parse(payload: Any, now: float) -> list[QuotaLimit]:
    buckets = payload.get("buckets") if isinstance(payload, dict) else None
    if not isinstance(buckets, list):
        return []

    # Deduplicate per modelId, preferring REQUESTS when both REQUESTS and TOKENS exist.
    by_model: dict[str, tuple[int, float, Optional[float]]] = {}
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        model_id = str(bucket.get("modelId") or "").strip()
        if not model_id:
            continue
        raw_rem = number(bucket.get("remainingFraction"))
        if raw_rem is None:
            continue
        rem_frac = max(0.0, min(1.0, raw_rem))
        resets_at = _parse_reset_time(bucket.get("resetTime"))
        token_type = str(bucket.get("tokenType") or "").upper()
        priority = 2 if token_type == "REQUESTS" else (1 if not token_type else 0)
        prev = by_model.get(model_id)
        if prev is None or priority > prev[0] or (priority == prev[0] and rem_frac < prev[1]):
            by_model[model_id] = (priority, rem_frac, resets_at)

    # Collapse per-model buckets into model families, keeping the tightest constraint.
    by_family: dict[str, tuple[str, float, Optional[float]]] = {}
    for model_id, (_, rem_frac, resets_at) in by_model.items():
        fam_key, fam_label = _family_for_model(model_id)
        existing = by_family.get(fam_key)
        if existing is None:
            by_family[fam_key] = (fam_label, rem_frac, resets_at)
            continue
        _, prev_rem, prev_reset = existing
        tighter = rem_frac < prev_rem or (
            rem_frac == prev_rem
            and resets_at is not None
            and (prev_reset is None or resets_at < prev_reset)
        )
        if tighter:
            by_family[fam_key] = (fam_label, rem_frac, resets_at)

    ordered = sorted(by_family.items(), key=lambda item: (_FAMILY_ORDER.get(item[0], 99), item[0]))
    out: list[QuotaLimit] = []
    for fam_key, (fam_label, rem_frac, resets_at) in ordered:
        used_frac = 1.0 - rem_frac
        out.append(
            QuotaLimit(
                limit_key=fam_key,
                label=fam_label,
                unit="percent",
                source=SOURCE_ENDPOINT,
                fetched_at=now,
                used=round(used_frac * 100.0, 2),
                limit=100.0,
                remaining=round(rem_frac * 100.0, 2),
                used_fraction=used_frac,
                resets_at=resets_at,
                **({"status": STATUS_EXHAUSTED} if rem_frac <= 0 else {}),
            )
        )
    return out
