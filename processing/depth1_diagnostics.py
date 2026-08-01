from __future__ import annotations

import json
import os
import re
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from pydantic import BaseModel, ConfigDict, Field


SCHEMA_VERSION = "depth1-diagnostics-v1"

RUN_STATUSES = {
    "completed",
    "completed_with_failures",
    "capped",
    "interrupted",
    "failed",
}

PAGINATION_STOP_REASONS = {
    "reported_count_reached",
    "no_pagination_detected",
    "next_control_missing",
    "next_control_disabled",
    "no_new_urls",
    "repeated_state",
    "pagination_cycle",
    "pagination_action_failed",
    "listing_page_failed",
    "configured_page_cap",
    "timeout",
    "blocked",
    "unexpected_error",
}

FAILURE_REASON_CODES = {
    "dns_failure",
    "connection_failure",
    "http_403",
    "http_404",
    "http_429",
    "http_5xx",
    "navigation_timeout",
    "render_timeout",
    "blocked_or_challenged",
    "captcha_detected",
    "empty_response",
    "empty_rendered_dom",
    "insufficient_content",
    "redirected_off_domain",
    "duplicate_url",
    "parser_exception",
    "parser_empty_result",
    "json_recovery_failure",
    "llm_request_failure",
    "llm_invalid_output",
    "shared_page_failure",
    "configured_detail_cap",
    "job_interrupted",
    "unexpected_error",
}

TRACKING_QUERY_PREFIXES = ("utm_",)
TRACKING_QUERY_KEYS = {
    "fbclid",
    "gclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "ga_source",
    "ga_medium",
    "ga_term",
    "ga_content",
    "ga_campaign",
}

CATALOG_REQUIRED_FIELDS = {
    "programme_name": ["courseName"],
    "university_name": ["universityName"],
    "programme_url": ["courseUrl"],
    "level_of_study": ["levelOfStudy"],
}

AUDIT_REQUIRED_FIELDS = {
    "programme_name": ["name", "programName", "programmeName"],
    "university_name": ["universityName"],
    "programme_url": ["url", "programUrl", "programmeUrl"],
    "level_of_study": ["level"],
}

FIELD_ALIASES = {
    "programme_name": {
        "catalog": ["courseName"],
        "audit": ["name", "programName", "programmeName"],
    },
    "university_name": {
        "catalog": ["universityName"],
        "audit": ["universityName"],
    },
    "programme_url": {
        "catalog": ["courseUrl"],
        "audit": ["url", "programUrl", "programmeUrl"],
    },
    "level_of_study": {
        "catalog": ["levelOfStudy"],
        "audit": ["level"],
    },
    "duration": {
        "catalog": ["duration"],
        "audit": ["duration"],
    },
    "credits_and_unit": {
        "catalog": ["credits", "creditsUnit"],
        "audit": ["credits", "creditsUnit"],
    },
    "mode": {
        "catalog": ["modeOfStudy"],
        "audit": ["mode"],
    },
    "location": {
        "catalog": ["location"],
        "audit": ["location"],
    },
    "language": {
        "catalog": ["language"],
        "audit": ["language_of_instruction"],
    },
    "fees": {
        "catalog": ["fees"],
        "audit": [
            "fees",
            "fee_international",
            "fee_domestic",
            "fee_eu",
            "fee_state",
            "fee_out_of_state",
        ],
    },
    "entry_requirements": {
        "catalog": ["ucasEntryRequirements"],
        "audit": [
            "entryRequirements",
            "entry_requirements_general",
            "entry_requirements_international",
            "ucasEntryRequirements",
            "entry_alevel",
            "entry_ib",
            "entry_gpa",
            "entry_sat",
            "entry_act",
        ],
    },
    "english_language_requirements": {
        "catalog": ["englishRequirements"],
        "audit": [
            "englishRequirements",
            "entry_ielts",
            "entry_toefl",
            "entry_pte",
            "entry_duolingo",
            "entry_cambridge",
            "entry_other_english",
        ],
    },
    "intakes": {
        "catalog": ["intake_dates", "intakes"],
        "audit": ["intake_dates"],
    },
    "scholarships_or_financial_aid": {
        "catalog": ["scholarship", "financial_aid"],
        "audit": ["scholarship", "scholarship_details", "financial_aid"],
    },
    "description": {
        "catalog": ["description"],
        "audit": ["description"],
    },
    "subject_area": {
        "catalog": ["subjectArea", "narrow_subject", "broad_subject"],
        "audit": ["narrow_subject", "broad_subject", "department", "faculty"],
    },
}


class DiagnosticModel(BaseModel):
    model_config = ConfigDict(extra="allow")


class Depth1Failure(DiagnosticModel):
    stage: str = ""
    reason_code: str = "unexpected_error"
    url: str = ""
    message: str = ""
    details: dict = Field(default_factory=dict)


class ProgrammeCandidateLinkDiagnostic(DiagnosticModel):
    raw_url: str = ""
    resolved_url: str = ""
    canonical_url: str = ""
    anchor_or_candidate_title: str = ""
    discovery_source: str = "other"
    listing_state_or_page: str = ""
    route_classification: str = ""
    accepted: bool = False
    rejection_reason: Optional[str] = None
    duplicate_of_url: Optional[str] = None


class PaginationStateDiagnostic(DiagnosticModel):
    state_index: int = 0
    url: str = ""
    action_type: str = "initial"
    action_target: Optional[str] = None
    action_succeeded: bool = True
    programme_urls_before: int = 0
    programme_urls_after: int = 0
    new_unique_urls: int = 0
    duration_ms: int = 0
    failure_reason: Optional[str] = None


class DetailPageDiagnostic(DiagnosticModel):
    programme_url: str = ""
    canonical_url: str = ""
    programme_title_hint: Optional[str] = None
    scheduled: bool = True
    attempted: bool = True
    acquisition_strategy: Optional[str] = "playwright"
    http_status: Optional[int] = None
    retry_count: int = 0
    duration_ms: int = 0
    content_characters: int = 0
    content_usable: bool = False
    parse_attempted: bool = False
    parse_succeeded: bool = False
    enrichment_attempted: bool = False
    enrichment_succeeded: bool = False
    llm_invoked: bool = False
    fields_found: list[str] = Field(default_factory=list)
    field_sources_by_field: dict = Field(default_factory=dict)
    missing_required_catalog_fields: list[str] = Field(default_factory=list)
    missing_required_audit_fields: list[str] = Field(default_factory=list)
    failure_stage: Optional[str] = None
    failure_reason: Optional[str] = None
    failure_message: str = ""


class Depth1Manifest(DiagnosticModel):
    schema_version: str = SCHEMA_VERSION
    run_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    started_at: str = ""
    completed_at: Optional[str] = None
    seed_url: str = ""
    final_seed_url: Optional[str] = None
    university: Optional[str] = None
    mode: str = "audit"
    locale: Optional[str] = None
    status: str = "failed"
    reported_program_count: Optional[int] = None
    reported_count_source: Optional[str] = None
    reported_count_text: Optional[str] = None
    depth1_complete: bool = False
    discovery: dict = Field(default_factory=dict)
    detail_processing: dict = Field(default_factory=dict)
    field_coverage: dict = Field(default_factory=dict)
    llm_usage: dict = Field(default_factory=dict)
    failures: list[Depth1Failure] = Field(default_factory=list)
    aggregate_metrics: dict = Field(default_factory=dict)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dump(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if hasattr(value, "dict"):
        return value.dict()
    return value


def _as_dict(value: Any) -> dict:
    value = _dump(value)
    if isinstance(value, dict):
        return dict(value)
    return {}


def _as_list(value: Any) -> list:
    value = _dump(value)
    if isinstance(value, list):
        return list(value)
    return []


def _get(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def normalize_mode(value: str) -> str:
    mode = str(value or "audit").strip().lower()
    return "catalog" if mode == "catalog" else "audit"


def canonicalize_url(url: str, base_url: str = "") -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if base_url:
        try:
            raw = urljoin(base_url, raw)
        except Exception:
            pass
    try:
        parsed = urlparse(raw)
    except Exception:
        return raw.strip().lower().rstrip("/")

    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/")

    kept_pairs = []
    for key, value in parse_qsl(parsed.query or "", keep_blank_values=True):
        key_l = key.lower()
        if key_l in TRACKING_QUERY_KEYS:
            continue
        if any(key_l.startswith(prefix) for prefix in TRACKING_QUERY_PREFIXES):
            continue
        kept_pairs.append((key, value))
    query = urlencode(sorted(kept_pairs), doseq=True)
    return urlunparse((scheme, netloc, path, "", query, ""))


def non_empty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        text = " ".join(value.split()).strip()
        return bool(text) and text.lower() not in {"unknown", "n/a", "none", "null"}
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return bool(value)


def first_non_empty(data: dict, aliases: list[str]) -> Any:
    for alias in aliases:
        value = data.get(alias)
        if non_empty(value):
            return value
    return ""


def safe_rate(numerator: int, denominator: Optional[int]) -> Optional[float]:
    if denominator is None:
        return None
    try:
        denominator_int = int(denominator)
    except Exception:
        return None
    if denominator_int <= 0:
        return None
    return round(int(numerator or 0) / denominator_int, 6)


def bounded_text(value: Any, limit: int = 500) -> str:
    text = " ".join(str(value or "").split()).strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


SECRET_KEY_RE = re.compile(
    r"(secret|token|password|passwd|pwd|api[_-]?key|authorization|bearer|session)",
    re.IGNORECASE,
)

SECRET_TEXT_PATTERNS = [
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(r"(Authorization\s*:\s*)[^\s,;]+", re.IGNORECASE),
    re.compile(
        r"((?:api[_-]?key|token|secret|password|session)[\"'\s:=]+)[A-Za-z0-9._~+/=-]{6,}",
        re.IGNORECASE,
    ),
]


def _secret_env_values() -> list[str]:
    values = []
    for key, value in os.environ.items():
        if not value or len(value) < 6:
            continue
        if SECRET_KEY_RE.search(key):
            values.append(value)
    values.sort(key=len, reverse=True)
    return values[:100]


def sanitize_secret_text(value: Any) -> str:
    text = str(value or "")
    for secret in _secret_env_values():
        if secret and secret in text:
            text = text.replace(secret, "[REDACTED]")
    for pattern in SECRET_TEXT_PATTERNS:
        text = pattern.sub(lambda m: f"{m.group(1) if m.groups() else ''}[REDACTED]", text)
    return text


def sanitize_diagnostic_value(value: Any, *, max_string: int = 2000) -> Any:
    if isinstance(value, dict):
        sanitized = {}
        for key, item in value.items():
            key_text = str(key)
            if SECRET_KEY_RE.search(key_text):
                sanitized[key_text] = "[REDACTED]"
            else:
                sanitized[key_text] = sanitize_diagnostic_value(
                    item,
                    max_string=max_string,
                )
        return sanitized
    if isinstance(value, list):
        return [
            sanitize_diagnostic_value(item, max_string=max_string)
            for item in value
        ]
    if isinstance(value, tuple):
        return [
            sanitize_diagnostic_value(item, max_string=max_string)
            for item in value
        ]
    if isinstance(value, str):
        return bounded_text(sanitize_secret_text(value), max_string)
    return value


def classify_failure_reason(
    *,
    stage: str = "",
    status_detail: str = "",
    http_status: Optional[int] = None,
    error: Any = "",
    skip_reason: str = "",
) -> str:
    text = " ".join(
        str(part or "")
        for part in [stage, status_detail, error, skip_reason]
    ).lower()
    try:
        status = int(http_status or 0)
    except Exception:
        status = 0

    if "cap" in text or "configured_detail_cap" in text:
        return "configured_detail_cap"
    if status == 403:
        return "http_403"
    if status == 404:
        return "http_404"
    if status == 429:
        return "http_429"
    if 500 <= status <= 599:
        return "http_5xx"
    if "captcha" in text:
        return "captcha_detected"
    if any(term in text for term in ["cloudflare", "challenge", "access denied", "blocked"]):
        return "blocked_or_challenged"
    if any(term in text for term in ["dns", "name resolution", "getaddrinfo", "enotfound"]):
        return "dns_failure"
    if any(term in text for term in ["connection refused", "connection reset", "connecterror", "connection failure"]):
        return "connection_failure"
    if "navigation" in text and "timeout" in text:
        return "navigation_timeout"
    if "render_timed_out" in text or ("render" in text and "timeout" in text):
        return "render_timeout"
    if "timeout" in text or "timed out" in text:
        return "render_timeout"
    if "empty rendered dom" in text:
        return "empty_rendered_dom"
    if "empty response" in text:
        return "empty_response"
    if "empty or too short" in text or "too short" in text or "insufficient" in text:
        return "insufficient_content"
    if "redirected off domain" in text:
        return "redirected_off_domain"
    if "duplicate" in text:
        return "duplicate_url"
    if "recovery" in text and "json" in text:
        return "json_recovery_failure"
    if "invalid json" in text or "parse_failed" in text or "json response" in text:
        return "llm_invalid_output"
    if "parser_empty" in text or "no programme" in text or "no valid" in text:
        return "parser_empty_result"
    if "parser" in text or "parse" in text:
        return "parser_exception"
    if "openrouter" in text or "model_failed" in text or "llm_request" in text:
        return "llm_request_failure"
    if "shared" in text or "enrichment" in text:
        return "shared_page_failure"
    if "interrupted" in text or "runtime_limit" in text or "max_runtime" in text:
        return "job_interrupted"
    return "unexpected_error"


def failure_stage_from_detail_task(task: Any) -> Optional[str]:
    status = str(_get(task, "status", "") or "")
    status_detail = str(_get(task, "statusDetail", "") or "")
    skip_reason = str(_get(task, "skipReason", "") or "")
    if status == "skipped":
        return "detail_cap" if "cap" in skip_reason.lower() else "skipped"
    if status != "failed":
        return None
    if status_detail in {"render_timed_out", "render_failed"}:
        return "detail_acquisition"
    if status_detail == "markdown_failed":
        return "content_preparation"
    if status_detail in {"model_timed_out", "model_failed"}:
        return "llm"
    if status_detail in {"parse_failed", "no_programme_found", "generic_detail_result", "non_award_short_course"}:
        return "parser"
    return "detail_processing"


def normalize_discovery_source(source: str) -> str:
    lower = str(source or "").strip().lower()
    if "api" in lower:
        return "captured API"
    if "embedded" in lower or "state" in lower or "json" in lower:
        return "embedded JSON"
    if "text" in lower:
        return "text block"
    if "second" in lower or "source" in lower or "analysed" in lower:
        return "second-hop page"
    if "anchor" in lower or lower in {"", "link", "seed"}:
        return "anchor"
    return "other"


def _candidate_url(candidate: Any) -> str:
    return str(
        _get(candidate, "resolvedUrl", "")
        or _get(candidate, "url", "")
        or ""
    ).strip()


def _candidate_title(candidate: Any) -> str:
    return str(
        _get(candidate, "name", "")
        or _get(candidate, "text", "")
        or ""
    ).strip()


def build_candidate_link_diagnostics(
    *,
    seed_url: str,
    candidates: list[Any] | None = None,
    filtered_links: list[dict] | None = None,
    rejected_links: list[dict] | None = None,
) -> tuple[list[ProgrammeCandidateLinkDiagnostic], dict]:
    records: list[ProgrammeCandidateLinkDiagnostic] = []
    seen: dict[str, str] = {}

    source_items: list[dict] = []
    for candidate in candidates or []:
        data = _as_dict(candidate)
        raw_url = data.get("url") or data.get("resolvedUrl") or ""
        resolved_url = data.get("resolvedUrl") or raw_url
        source = normalize_discovery_source(
            data.get("source")
            or data.get("candidateKind")
            or data.get("discoveredFrom")
            or ""
        )
        source_items.append(
            {
                "raw_url": raw_url,
                "resolved_url": resolved_url,
                "title": data.get("name") or "",
                "source": source,
                "listing_state_or_page": data.get("sourceUrl") or seed_url,
                "route_classification": data.get("routeKind") or data.get("candidateKind") or "",
                "accepted": not bool(data.get("rejected")),
                "rejection_reason": data.get("rejectionReason") or data.get("skipReason") or None,
            }
        )

    if not source_items:
        for link in filtered_links or []:
            source_items.append(
                {
                    "raw_url": link.get("href") or "",
                    "resolved_url": link.get("href") or "",
                    "title": link.get("text") or "",
                    "source": "anchor",
                    "listing_state_or_page": link.get("sourceUrl") or seed_url,
                    "route_classification": f"score:{link.get('score', '')}",
                    "accepted": True,
                    "rejection_reason": None,
                }
            )

    for item in source_items:
        canonical = canonicalize_url(item["resolved_url"], seed_url)
        duplicate_of = None
        accepted = bool(item["accepted"])
        rejection_reason = item["rejection_reason"]
        if canonical and canonical in seen:
            duplicate_of = seen[canonical]
            accepted = False
            rejection_reason = rejection_reason or "duplicate_url"
        elif canonical:
            seen[canonical] = canonical
        records.append(
            ProgrammeCandidateLinkDiagnostic(
                raw_url=item["raw_url"],
                resolved_url=item["resolved_url"],
                canonical_url=canonical,
                anchor_or_candidate_title=item["title"],
                discovery_source=item["source"],
                listing_state_or_page=item["listing_state_or_page"],
                route_classification=item["route_classification"],
                accepted=accepted,
                rejection_reason=rejection_reason,
                duplicate_of_url=duplicate_of,
            )
        )

    for link in rejected_links or []:
        raw_url = str(link.get("href") or "")
        canonical = canonicalize_url(raw_url, seed_url)
        reason = str(link.get("reason") or "rejected")
        duplicate_of = seen.get(canonical) if canonical and "duplicate" in reason.lower() else None
        records.append(
            ProgrammeCandidateLinkDiagnostic(
                raw_url=raw_url,
                resolved_url=raw_url,
                canonical_url=canonical,
                anchor_or_candidate_title=str(link.get("text") or ""),
                discovery_source="anchor",
                listing_state_or_page=str(link.get("sourceUrl") or seed_url),
                route_classification=f"score:{link.get('score', '')}",
                accepted=False,
                rejection_reason=reason,
                duplicate_of_url=duplicate_of,
            )
        )

    raw_count = len(records)
    accepted_records = [item for item in records if item.accepted]
    rejected_records = [item for item in records if not item.accepted]
    unique_urls = {
        item.canonical_url
        for item in accepted_records
        if item.canonical_url
    }
    by_source = Counter(item.discovery_source for item in records)
    by_rejection = Counter(
        item.rejection_reason or "accepted"
        for item in records
        if not item.accepted
    )
    duplicates = [
        item for item in records
        if item.duplicate_of_url or (item.rejection_reason or "") == "duplicate_url"
    ]
    summary = {
        "raw_candidate_count": raw_count,
        "accepted_candidate_count": len(accepted_records),
        "rejected_candidate_count": len(rejected_records),
        "canonical_unique_programme_count": len(unique_urls),
        "duplicate_count": len(duplicates),
        "counts_by_discovery_source": dict(sorted(by_source.items())),
        "counts_by_rejection_reason": dict(sorted(by_rejection.items())),
    }
    return records, summary


def summarize_pagination_states(
    states: list[Any] | None,
    *,
    configured_page_limit: Optional[int] = None,
    detected_count: int = 0,
    reported_program_count: Optional[int] = None,
    discovered_count: Optional[int] = None,
) -> dict:
    parsed_states = [
        _as_dict(item)
        for item in states or []
    ]
    detected_mechanisms = sorted(
        {
            str(item.get("action_type") or "other")
            for item in parsed_states
            if str(item.get("action_type") or "initial") != "initial"
        }
    )
    if detected_count and "next_link" not in detected_mechanisms:
        detected_mechanisms.append("next_link")

    actions = [
        item for item in parsed_states
        if str(item.get("action_type") or "initial") != "initial"
    ]
    successful_actions = [
        item for item in actions
        if bool(item.get("action_succeeded", False))
    ]
    state_urls = [canonicalize_url(str(item.get("url") or "")) for item in parsed_states]
    repeated_state = len([url for url in state_urls if url]) != len({url for url in state_urls if url})
    cycle_detected = False
    for index, url in enumerate(state_urls):
        if url and url in state_urls[:index]:
            cycle_detected = True
            break

    limit_reached = False
    if configured_page_limit is not None:
        try:
            limit_reached = len(parsed_states) >= int(configured_page_limit)
        except Exception:
            limit_reached = False

    explicit_failure = next(
        (
            str(item.get("failure_reason") or "")
            for item in parsed_states
            if item.get("failure_reason")
        ),
        "",
    )
    action_new = sum(int(item.get("new_unique_urls") or 0) for item in actions)

    stop_reason = "unexpected_error"
    if reported_program_count and discovered_count is not None and discovered_count >= reported_program_count:
        stop_reason = "reported_count_reached"
    elif limit_reached:
        stop_reason = "configured_page_cap"
    elif cycle_detected:
        stop_reason = "pagination_cycle"
    elif repeated_state:
        stop_reason = "repeated_state"
    elif explicit_failure:
        stop_reason = explicit_failure if explicit_failure in PAGINATION_STOP_REASONS else "pagination_action_failed"
    elif not detected_mechanisms:
        stop_reason = "no_pagination_detected"
    elif actions and not successful_actions:
        stop_reason = "pagination_action_failed"
    elif actions and action_new == 0:
        stop_reason = "no_new_urls"
    else:
        stop_reason = "next_control_missing"

    return {
        "pagination_mechanisms_detected": detected_mechanisms,
        "states_pages_visited": len(parsed_states),
        "actions_attempted": len(actions),
        "successful_actions": len(successful_actions),
        "unique_urls_added_by_state": [
            {
                "state_index": int(item.get("state_index") or index),
                "action_type": str(item.get("action_type") or "initial"),
                "new_unique_urls": int(item.get("new_unique_urls") or 0),
            }
            for index, item in enumerate(parsed_states)
        ],
        "repeated_state_detected": repeated_state,
        "pagination_cycle_detected": cycle_detected,
        "configured_page_limit": configured_page_limit,
        "limit_reached": limit_reached,
        "stop_reason": stop_reason,
    }


def missing_required_fields(data: dict, required_aliases: dict[str, list[str]]) -> list[str]:
    missing = []
    for field_name, aliases in required_aliases.items():
        if not first_non_empty(data, aliases):
            missing.append(field_name)
    return missing


def canonical_fields_found(data: dict, mode: str) -> list[str]:
    found = []
    mode = normalize_mode(mode)
    for field_name, aliases_by_mode in FIELD_ALIASES.items():
        aliases = aliases_by_mode.get(mode) or []
        if first_non_empty(data, aliases):
            found.append(field_name)
    return found


def field_source_for_canonical_field(
    field_sources: dict,
    field_name: str,
    mode: str,
) -> str:
    aliases = FIELD_ALIASES.get(field_name, {}).get(normalize_mode(mode), [])
    for alias in aliases:
        source = _as_dict(field_sources.get(alias))
        source_type = str(source.get("sourceType") or "").strip()
        if source_type:
            return source_type
    return ""


def build_detail_page_record(task: Any, *, mode: str) -> DetailPageDiagnostic:
    task_dict = _as_dict(task)
    parsed = _as_dict(task_dict.get("parsedResult") or {})
    mode = normalize_mode(mode)
    programme_url = str(
        task_dict.get("resolvedUrl")
        or task_dict.get("candidateUrl")
        or parsed.get("courseUrl")
        or parsed.get("url")
        or ""
    )
    canonical = canonicalize_url(programme_url)
    status = str(task_dict.get("status") or "")
    status_detail = str(task_dict.get("statusDetail") or "")
    skip_reason = str(task_dict.get("skipReason") or "")
    attempted = status in {"succeeded", "failed", "running"}
    scheduled = bool(task_dict.get("selected"))
    content_chars = int(
        task_dict.get("markdownChars")
        or task_dict.get("markdownCharsAfterCompaction")
        or task_dict.get("compactedMarkdownChars")
        or task_dict.get("rawMarkdownChars")
        or 0
    )
    content_usable = bool(content_chars >= 100 and status_detail != "markdown_failed")
    llm_invoked = bool(
        task_dict.get("modelUsed")
        or int(task_dict.get("modelCallElapsedMs") or 0) > 0
        or status_detail in {"model_timed_out", "model_failed", "parse_failed"}
    )
    parse_attempted = bool(llm_invoked or status_detail in {"parse_failed", "no_programme_found"})
    parse_succeeded = status == "succeeded"
    fields_found = canonical_fields_found(parsed, mode)
    field_sources = _as_dict(task_dict.get("fieldSources") or {})
    field_sources_by_field = {}
    for field_name in fields_found:
        source_type = field_source_for_canonical_field(field_sources, field_name, mode)
        if source_type:
            field_sources_by_field[field_name] = source_type
        elif llm_invoked and status == "succeeded":
            field_sources_by_field[field_name] = "llm_detail_extraction"
        elif task_dict.get("baseFallbackUsed"):
            field_sources_by_field[field_name] = "deterministic_listing_fallback"
        else:
            field_sources_by_field[field_name] = "unknown"

    failure_stage = failure_stage_from_detail_task(task_dict)
    failure_reason = None
    failure_message = ""
    if status in {"failed", "skipped"}:
        failure_reason = classify_failure_reason(
            stage=failure_stage or status,
            status_detail=status_detail,
            http_status=task_dict.get("httpStatus"),
            error=task_dict.get("errorMessage") or task_dict.get("error"),
            skip_reason=skip_reason,
        )
        failure_message = sanitize_secret_text(
            task_dict.get("errorMessage")
            or task_dict.get("error")
            or skip_reason
            or status_detail
        )[:500]

    return DetailPageDiagnostic(
        programme_url=programme_url,
        canonical_url=canonical,
        programme_title_hint=task_dict.get("candidateName") or None,
        scheduled=scheduled,
        attempted=attempted,
        acquisition_strategy="playwright" if scheduled else None,
        http_status=(
            int(task_dict.get("httpStatus") or 0)
            if task_dict.get("httpStatus")
            else None
        ),
        retry_count=int(task_dict.get("pacingRetryCount") or 0),
        duration_ms=int(task_dict.get("taskElapsedMs") or 0),
        content_characters=content_chars,
        content_usable=content_usable,
        parse_attempted=parse_attempted,
        parse_succeeded=parse_succeeded,
        enrichment_attempted=bool(task_dict.get("fieldEnrichmentAttempted")),
        enrichment_succeeded=bool(
            int(task_dict.get("fieldEnrichmentFieldsFilled") or 0) > 0
            or int(task_dict.get("fieldEnrichmentRulesMatched") or 0) > 0
        ),
        llm_invoked=llm_invoked,
        fields_found=fields_found,
        field_sources_by_field=field_sources_by_field,
        missing_required_catalog_fields=missing_required_fields(
            parsed,
            CATALOG_REQUIRED_FIELDS,
        ),
        missing_required_audit_fields=missing_required_fields(
            parsed,
            AUDIT_REQUIRED_FIELDS,
        ),
        failure_stage=failure_stage,
        failure_reason=failure_reason,
        failure_message=failure_message,
    )


def output_rows_for_mode(response: Any, mode: str) -> list[Any]:
    if normalize_mode(mode) == "catalog":
        return _as_list(_get(response, "catalogRows", []))
    rows = _as_list(_get(response, "programmes", []))
    if rows:
        return rows
    return _as_list(_get(response, "programs", []))


def compute_field_coverage(
    rows: list[Any],
    detail_pages: list[DetailPageDiagnostic],
    *,
    mode: str,
) -> dict:
    mode = normalize_mode(mode)
    row_dicts = [_as_dict(row) for row in rows or []]
    row_count = len(row_dicts)
    source_counts_by_field: dict[str, Counter] = {
        field: Counter() for field in FIELD_ALIASES
    }
    for detail in detail_pages:
        for field_name, source_type in (detail.field_sources_by_field or {}).items():
            if source_type == "field_enrichment":
                source_counts_by_field[field_name]["shared_page_enrichment"] += 1
            elif source_type == "llm_detail_extraction" or detail.llm_invoked:
                source_counts_by_field[field_name]["llm"] += 1
            elif source_type == "deterministic_listing_fallback":
                source_counts_by_field[field_name]["deterministic"] += 1
            else:
                source_counts_by_field[field_name][source_type or "unknown"] += 1

    coverage = {}
    for field_name, aliases_by_mode in FIELD_ALIASES.items():
        aliases = aliases_by_mode.get(mode) or []
        present = sum(1 for row in row_dicts if first_non_empty(row, aliases))
        missing = max(0, row_count - present)
        source_counts = dict(sorted(source_counts_by_field[field_name].items()))
        coverage[field_name] = {
            "present": present,
            "missing": missing,
            "fill_percentage": safe_rate(present, row_count),
            "source_counts": source_counts,
            "resolved_before_llm": int(source_counts.get("deterministic", 0)),
            "resolved_by_llm": int(source_counts.get("llm", 0)),
            "resolved_through_shared_page_enrichment": int(
                source_counts.get("shared_page_enrichment", 0)
            ),
            "aliases": aliases,
        }
    return coverage


def row_is_complete(data: dict, required_aliases: dict[str, list[str]]) -> bool:
    return not missing_required_fields(data, required_aliases)


def build_detail_processing_section(
    *,
    response: Any,
    candidate_records: list[ProgrammeCandidateLinkDiagnostic],
    mode: str,
) -> tuple[dict, list[DetailPageDiagnostic]]:
    debug_tasks = _as_list(_get(response, "debugDetailExtractions", []))
    detail_pages = [
        build_detail_page_record(task, mode=mode)
        for task in debug_tasks
    ]
    discovered_unique = {
        item.canonical_url
        for item in candidate_records
        if item.accepted and item.canonical_url
    }
    eligible_unique = {
        detail.canonical_url
        for detail in detail_pages
        if detail.canonical_url
        and (
            detail.scheduled
            or detail.failure_reason == "configured_detail_cap"
            or "benchmark_sample" in str(detail.failure_message)
        )
    }
    scheduled = [detail for detail in detail_pages if detail.scheduled]
    attempted = [detail for detail in detail_pages if detail.attempted]
    acquired = [
        detail for detail in attempted
        if detail.http_status is not None
        and detail.failure_reason
        not in {"navigation_timeout", "render_timeout", "connection_failure", "dns_failure"}
    ]
    usable = [detail for detail in attempted if detail.content_usable]
    parsed = [detail for detail in detail_pages if detail.parse_succeeded]
    enriched = [detail for detail in detail_pages if detail.enrichment_succeeded]
    catalog_complete = [
        detail for detail in parsed
        if not detail.missing_required_catalog_fields
    ]
    audit_complete = [
        detail for detail in parsed
        if not detail.missing_required_audit_fields
    ]
    failed = [
        detail for detail in detail_pages
        if detail.attempted
        and detail.failure_stage
        and detail.failure_reason != "configured_detail_cap"
    ]
    capped = [
        detail for detail in detail_pages
        if detail.failure_reason == "configured_detail_cap"
    ]
    skipped = [
        detail for detail in detail_pages
        if not detail.attempted and detail.failure_reason != "configured_detail_cap"
    ]
    summary = _as_dict(_get(response, "debugDetailExtraction", {}) or {})
    configured_cap = summary.get("detailCapApplied") or summary.get("maxDetailPages")

    return {
        "configured_detail_cap": configured_cap,
        "depth1_complete": bool(
            discovered_unique
            and len(capped) == 0
            and len(scheduled) == len(attempted)
            and len(failed) == 0
        ),
        "counts": {
            "discovered_urls": len(discovered_unique),
            "eligible_urls": len(eligible_unique) if eligible_unique else len(discovered_unique),
            "scheduled_urls": len(scheduled),
            "attempted_urls": len(attempted),
            "successfully_acquired_urls": len(acquired),
            "content_usable_urls": len(usable),
            "parsed_urls": len(parsed),
            "enriched_urls": len(enriched),
            "catalog_complete_rows": len(catalog_complete),
            "audit_complete_rows": len(audit_complete),
            "failed_urls": len(failed),
            "skipped_urls": len(skipped),
            "capped_urls": len(capped),
        },
        "pages": [
            sanitize_diagnostic_value(detail.model_dump(mode="json"))
            for detail in detail_pages
        ],
    }, detail_pages


def build_llm_usage(response: Any, detail_pages: list[DetailPageDiagnostic]) -> dict:
    detail_summary = _as_dict(_get(response, "debugDetailExtraction", {}) or {})
    model_ids = sorted(
        {
            str(_get(task, "modelUsed", "") or "")
            for task in _as_list(_get(response, "debugDetailExtractions", []))
            if str(_get(task, "modelUsed", "") or "")
        }
    )
    response_model = str(_get(response, "modelUsed", "") or "")
    if response_model:
        model_ids.append(response_model)
    model_ids = sorted(set(model_ids))
    rows_invoking = sum(1 for detail in detail_pages if detail.llm_invoked)
    parse_or_recovery_failures = [
        detail for detail in detail_pages
        if detail.failure_reason in {"llm_invalid_output", "json_recovery_failure", "parser_exception"}
    ]
    return {
        "llm_invoked": bool(rows_invoking or detail_summary.get("modelCallsAttempted")),
        "invocation_count": int(detail_summary.get("modelCallsAttempted") or rows_invoking or 0),
        "model_identifiers": model_ids,
        "input_tokens": None,
        "output_tokens": None,
        "estimated_cost": None,
        "rows_invoking_llm": rows_invoking,
        "fields_present_before_llm": None,
        "fields_added_or_changed_by_llm": None,
        "parse_or_recovery_failures": len(parse_or_recovery_failures),
        "limitations": [
            "Provider token usage is not currently propagated by the extraction helpers.",
            "Field-level before/after LLM diffs are approximated from task field sources and fallback status.",
        ],
    }


def build_failures(
    *,
    response: Any,
    detail_pages: list[DetailPageDiagnostic],
    seed_acquisition: dict,
) -> list[Depth1Failure]:
    failures: list[Depth1Failure] = []
    if seed_acquisition.get("terminal_outcome") not in {"success", "partial_success", None, ""}:
        failures.append(
            Depth1Failure(
                stage="seed_acquisition",
                reason_code=classify_failure_reason(
                    stage="seed_acquisition",
                    http_status=seed_acquisition.get("http_status"),
                    error=seed_acquisition.get("error") or seed_acquisition.get("terminal_outcome"),
                ),
                url=str(seed_acquisition.get("initial_url") or ""),
                message=str(seed_acquisition.get("error") or seed_acquisition.get("terminal_outcome") or ""),
                details=sanitize_diagnostic_value(seed_acquisition),
            )
        )
    for detail in detail_pages:
        if (
            detail.attempted
            and detail.failure_reason
            and detail.failure_reason != "configured_detail_cap"
        ):
            failures.append(
                Depth1Failure(
                    stage=detail.failure_stage or "detail_processing",
                    reason_code=detail.failure_reason,
                    url=detail.programme_url,
                    message=detail.failure_message,
                    details={
                        "http_status": detail.http_status,
                        "content_characters": detail.content_characters,
                        "llm_invoked": detail.llm_invoked,
                    },
                )
            )
    diagnostics = _as_dict(_get(response, "diagnostics", {}) or {})
    for item in diagnostics.get("fatalErrors") or []:
        item = _as_dict(item)
        failures.append(
            Depth1Failure(
                stage=str(item.get("stage") or "crawl"),
                reason_code=classify_failure_reason(
                    stage=str(item.get("stage") or ""),
                    error=item.get("error") or "",
                ),
                url=str(item.get("url") or ""),
                message=sanitize_secret_text(item.get("error") or "")[:500],
                details=sanitize_diagnostic_value(item),
            )
        )
    return failures


def determine_run_status(
    *,
    response: Any,
    detail_processing: dict,
    failures: list[Depth1Failure],
) -> str:
    diagnostics = _as_dict(_get(response, "diagnostics", {}) or {})
    detail_counts = detail_processing.get("counts") or {}
    capped = int(detail_counts.get("capped_urls") or 0) > 0 or bool(
        diagnostics.get("stoppedByCap")
    )
    interrupted = bool(
        _get(response, "partial", False)
        or diagnostics.get("partialResponse")
        or diagnostics.get("runtimeStoppedExecution")
        or diagnostics.get("stoppedByRuntimeBudget")
    )
    completion_status = str(diagnostics.get("completionStatus") or "").lower()
    if capped:
        return "capped"
    if interrupted:
        return "interrupted"
    if completion_status == "failed" and not detail_counts.get("parsed_urls"):
        return "failed"
    if failures or int(detail_counts.get("failed_urls") or 0) > 0:
        return "completed_with_failures"
    if completion_status == "failed":
        return "failed"
    return "completed"


def compute_aggregate_metrics(
    *,
    reported_program_count: Optional[int],
    discovery_summary: dict,
    detail_processing: dict,
    field_coverage: dict,
    llm_usage: dict,
) -> dict:
    counts = detail_processing.get("counts") or {}
    discovered = int(discovery_summary.get("canonical_unique_programme_count") or 0)
    eligible = int(counts.get("eligible_urls") or 0)
    scheduled = int(counts.get("scheduled_urls") or 0)
    attempted = int(counts.get("attempted_urls") or 0)
    acquired = int(counts.get("successfully_acquired_urls") or 0)
    usable = int(counts.get("content_usable_urls") or 0)
    parsed = int(counts.get("parsed_urls") or 0)
    catalog_complete = int(counts.get("catalog_complete_rows") or 0)
    audit_complete = int(counts.get("audit_complete_rows") or 0)
    rows_invoking_llm = int(llm_usage.get("rows_invoking_llm") or 0)

    populated_fields = sum(
        int(item.get("present") or 0)
        for item in field_coverage.values()
    )
    deterministic_fields = sum(
        int(item.get("resolved_before_llm") or 0)
        for item in field_coverage.values()
    )

    return {
        "discovery_count": discovered,
        "discovery_coverage": safe_rate(discovered, reported_program_count),
        "scheduled_detail_coverage": safe_rate(attempted, scheduled),
        "overall_detail_coverage": safe_rate(attempted, eligible),
        "acquisition_success_rate": safe_rate(acquired, attempted),
        "usable_content_rate": safe_rate(usable, attempted),
        "parse_success_rate": safe_rate(parsed, usable),
        "catalog_completeness_rate": safe_rate(catalog_complete, parsed),
        "audit_completeness_rate": safe_rate(audit_complete, parsed),
        "deterministic_field_rate": safe_rate(deterministic_fields, populated_fields),
        "llm_dependency_rate": safe_rate(rows_invoking_llm, parsed),
    }


def build_depth1_manifest(
    response: Any,
    *,
    university: Optional[str] = None,
    locale: Optional[str] = None,
    mode: Optional[str] = None,
    reported_program_count: Optional[int] = None,
    reported_count_source: Optional[str] = None,
    reported_count_text: Optional[str] = None,
    started_at: Optional[str] = None,
    completed_at: Optional[str] = None,
    sample_selection: Optional[dict] = None,
) -> Depth1Manifest:
    response_meta = _as_dict(_get(response, "responseMeta", {}) or {})
    diagnostics = _as_dict(_get(response, "diagnostics", {}) or {})
    mode = normalize_mode(mode or _get(response, "extractionMode", "") or response_meta.get("extractionMode"))
    seed_url = str(_get(response, "seedUrl", "") or response_meta.get("sourceSeedUrl") or "")
    final_seed_url = (
        diagnostics.get("seedAcquisition", {}).get("final_url")
        or response_meta.get("canonicalSeedUrl")
        or seed_url
    )
    seed_acquisition = _as_dict(diagnostics.get("seedAcquisition") or {})
    if not seed_acquisition:
        seed_acquisition = {
            "acquisition_strategy": "playwright",
            "initial_url": seed_url,
            "final_url": final_seed_url,
            "terminal_outcome": "unknown",
        }

    candidate_records, discovery_summary = build_candidate_link_diagnostics(
        seed_url=seed_url,
        candidates=_as_list(_get(response, "debugProgrammeCandidates", [])) or _as_list(_get(response, "programmeCandidates", [])),
        filtered_links=_as_list(_get(response, "debugFilteredLinks", [])),
        rejected_links=_as_list(_get(response, "debugRejectedLinks", [])),
    )
    pagination_states = _as_list(diagnostics.get("paginationStates") or [])
    pagination_summary = diagnostics.get("paginationSummary") or summarize_pagination_states(
        pagination_states,
        configured_page_limit=diagnostics.get("configuredPaginationPageLimit"),
        detected_count=int(diagnostics.get("paginationDetected") or 0),
        reported_program_count=reported_program_count,
        discovered_count=discovery_summary.get("canonical_unique_programme_count"),
    )
    discovery = {
        "seed_acquisition": sanitize_diagnostic_value(seed_acquisition),
        "candidate_links": [
            sanitize_diagnostic_value(item.model_dump(mode="json"))
            for item in candidate_records
        ],
        "candidate_summary": discovery_summary,
        "pagination_states": sanitize_diagnostic_value(pagination_states),
        "pagination_summary": sanitize_diagnostic_value(pagination_summary),
    }
    detail_processing, detail_pages = build_detail_processing_section(
        response=response,
        candidate_records=candidate_records,
        mode=mode,
    )
    rows = output_rows_for_mode(response, mode)
    field_coverage = compute_field_coverage(rows, detail_pages, mode=mode)
    llm_usage = build_llm_usage(response, detail_pages)
    failures = build_failures(
        response=response,
        detail_pages=detail_pages,
        seed_acquisition=seed_acquisition,
    )
    aggregate_metrics = compute_aggregate_metrics(
        reported_program_count=reported_program_count,
        discovery_summary=discovery_summary,
        detail_processing=detail_processing,
        field_coverage=field_coverage,
        llm_usage=llm_usage,
    )
    status = determine_run_status(
        response=response,
        detail_processing=detail_processing,
        failures=failures,
    )
    if sample_selection:
        detail_processing["sample_selection"] = sanitize_diagnostic_value(sample_selection)
        if sample_selection.get("limited") and status == "completed":
            status = "capped"
    return Depth1Manifest(
        started_at=started_at or response_meta.get("startedAt") or utc_now_iso(),
        completed_at=completed_at or response_meta.get("completedAt") or utc_now_iso(),
        seed_url=seed_url,
        final_seed_url=final_seed_url,
        university=university,
        mode=mode,
        locale=locale,
        status=status,
        reported_program_count=reported_program_count,
        reported_count_source=reported_count_source,
        reported_count_text=reported_count_text,
        depth1_complete=bool(
            status == "completed"
            and detail_processing.get("depth1_complete")
        ),
        discovery=discovery,
        detail_processing=sanitize_diagnostic_value(detail_processing),
        field_coverage=sanitize_diagnostic_value(field_coverage),
        llm_usage=sanitize_diagnostic_value(llm_usage),
        failures=failures,
        aggregate_metrics=aggregate_metrics,
    )


def top_failure_reasons(manifest: Depth1Manifest, limit: int = 8) -> list[tuple[str, int]]:
    counter = Counter(failure.reason_code for failure in manifest.failures)
    for page in manifest.detail_processing.get("pages") or []:
        reason = page.get("failure_reason")
        if reason == "configured_detail_cap":
            counter[reason] += 1
    return counter.most_common(limit)


def manifest_to_summary_markdown(manifest: Depth1Manifest) -> str:
    discovery_summary = manifest.discovery.get("candidate_summary") or {}
    pagination_summary = (
        manifest.discovery.get("pagination_summary")
        or {}
    )
    detail_counts = (
        manifest.detail_processing.get("counts")
        or {}
    )
    failures = top_failure_reasons(manifest)
    field_rows = []
    for field_name, item in manifest.field_coverage.items():
        pct = item.get("fill_percentage")
        pct_text = "n/a" if pct is None else f"{pct * 100:.1f}%"
        field_rows.append(
            f"| {field_name} | {item.get('present', 0)} | {item.get('missing', 0)} | {pct_text} |"
        )

    worst_pages = []
    for page in manifest.detail_processing.get("pages") or []:
        if page.get("failure_reason") or page.get("missing_required_catalog_fields") or page.get("missing_required_audit_fields"):
            missing = page.get("missing_required_catalog_fields") if manifest.mode == "catalog" else page.get("missing_required_audit_fields")
            worst_pages.append(
                (
                    page.get("programme_url") or "",
                    page.get("failure_reason") or f"missing: {', '.join(missing or [])}",
                )
            )
    worst_pages = worst_pages[:10]

    lines = [
        f"# Depth-1 Benchmark Summary: {manifest.university or 'Unknown University'}",
        "",
        f"- Run ID: `{manifest.run_id}`",
        f"- Status: `{manifest.status}`",
        f"- Mode: `{manifest.mode}`",
        f"- Seed: {manifest.seed_url}",
        f"- Final seed URL: {manifest.final_seed_url or 'n/a'}",
        f"- Reported programme count: {manifest.reported_program_count if manifest.reported_program_count is not None else 'null'}",
        f"- Discovered unique programme URLs: {discovery_summary.get('canonical_unique_programme_count', 0)}",
        f"- Pagination stop reason: `{pagination_summary.get('stop_reason', 'unknown')}`",
        f"- Pagination states/pages visited: {pagination_summary.get('states_pages_visited', 0)}",
        "",
        "## Detail-Page Funnel",
        "",
        f"- Eligible URLs: {detail_counts.get('eligible_urls', 0)}",
        f"- Scheduled URLs: {detail_counts.get('scheduled_urls', 0)}",
        f"- Attempted URLs: {detail_counts.get('attempted_urls', 0)}",
        f"- Successfully acquired URLs: {detail_counts.get('successfully_acquired_urls', 0)}",
        f"- Usable content URLs: {detail_counts.get('content_usable_urls', 0)}",
        f"- Parsed URLs: {detail_counts.get('parsed_urls', 0)}",
        f"- Failed URLs: {detail_counts.get('failed_urls', 0)}",
        f"- Capped URLs: {detail_counts.get('capped_urls', 0)}",
        "",
        "## Top Failure Reasons",
        "",
    ]
    if failures:
        lines.extend(f"- `{reason}`: {count}" for reason, count in failures)
    else:
        lines.append("- None recorded")
    lines.extend(
        [
            "",
            "## Field Coverage",
            "",
            "| Field | Present | Missing | Fill |",
            "|---|---:|---:|---:|",
            *field_rows,
            "",
            "## LLM Usage",
            "",
            f"- Invoked: {manifest.llm_usage.get('llm_invoked')}",
            f"- Invocation count: {manifest.llm_usage.get('invocation_count')}",
            f"- Models: {', '.join(manifest.llm_usage.get('model_identifiers') or []) or 'n/a'}",
            f"- Token usage: {manifest.llm_usage.get('input_tokens') or 'not exposed'} input / {manifest.llm_usage.get('output_tokens') or 'not exposed'} output",
            "",
            "## Worst-Performing Programme URLs",
            "",
        ]
    )
    if worst_pages:
        lines.extend(f"- {url}: `{reason}`" for url, reason in worst_pages)
    else:
        lines.append("- None recorded")
    if manifest.status in {"capped", "interrupted", "failed", "completed_with_failures"}:
        lines.extend(
            [
                "",
                "## Incomplete Run Notice",
                "",
                f"This run is `{manifest.status}`. Discovery, detail acquisition, parsing, and field completeness should not be interpreted as reliability fixes.",
            ]
        )
    return "\n".join(lines).strip() + "\n"


def write_manifest_artifacts(
    manifest: Depth1Manifest,
    *,
    output_root: str | Path = "artifacts/depth1",
) -> tuple[Path, Path]:
    run_dir = Path(output_root) / manifest.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = run_dir / "manifest.json"
    summary_path = run_dir / "summary.md"
    manifest_path.write_text(
        json.dumps(
            sanitize_diagnostic_value(manifest.model_dump(mode="json")),
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    summary_path.write_text(
        manifest_to_summary_markdown(manifest),
        encoding="utf-8",
    )
    return manifest_path, summary_path


def combined_summary_markdown(manifests: list[Depth1Manifest]) -> str:
    lines = [
        "# Combined Depth-1 Benchmark Summary",
        "",
        "| University | Status | Mode | Discovered | Attempted | Parsed | Dominant Failure |",
        "|---|---|---|---:|---:|---:|---|",
    ]
    for manifest in manifests:
        detail_counts = manifest.detail_processing.get("counts") or {}
        failure_reasons = top_failure_reasons(manifest, limit=1)
        dominant = failure_reasons[0][0] if failure_reasons else "none"
        lines.append(
            "| {university} | `{status}` | `{mode}` | {discovered} | {attempted} | {parsed} | `{dominant}` |".format(
                university=manifest.university or "Unknown",
                status=manifest.status,
                mode=manifest.mode,
                discovered=manifest.aggregate_metrics.get("discovery_count", 0),
                attempted=detail_counts.get("attempted_urls", 0),
                parsed=detail_counts.get("parsed_urls", 0),
                dominant=dominant,
            )
        )
    return "\n".join(lines).strip() + "\n"
