from __future__ import annotations

import asyncio
import random
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from processing.page_type import (
    PageTypeClassification,
    classify_universal_page_type,
)


UNIVERSAL_JOB_TTL = timedelta(minutes=30)
UNIVERSAL_TERMINAL_STATUSES = {
    "complete",
    "failed",
    "cancelled",
    "partial",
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


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def normalize_universal_url(url: str, base_url: str = "") -> str:
    """
    Normalize URLs for dedupe without throwing away meaningful query params.

    Tracking params are dropped, fragments are ignored, and query pairs are
    sorted for stable keys. Course/campus/mode/intake/page params remain.
    """
    raw = str(url or "").strip()
    if not raw:
        return ""
    if base_url:
        try:
            from urllib.parse import urljoin

            raw = urljoin(base_url, raw)
        except Exception:
            pass
    try:
        parsed = urlparse(raw)
    except Exception:
        return raw
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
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


def _url_domain(url: str) -> str:
    try:
        return urlparse(str(url or "")).netloc.lower()
    except Exception:
        return ""


def _queue_name_for_page_type(page_type: str) -> str:
    if page_type == "pagination":
        return "pagination_queue"
    if page_type == "programme_detail":
        return "detail_queue"
    if page_type in {
        "fee_or_funding",
        "entry_requirements",
        "english_requirements",
        "international_requirements",
        "scholarship",
        "support",
    }:
        return "enrichment_queue"
    if page_type in {
        "programme_listing",
        "faculty_or_subject_category",
        "unknown",
    }:
        return "listing_queue"
    return "skipped_urls"


@dataclass
class UniversalQueuedUrl:
    url: str
    normalized_url: str
    page_type: str = "unknown"
    discovered_from: str = ""
    anchor_text: str = ""
    reason: str = ""
    source_phase: str = ""

    def as_dict(self) -> dict:
        return {
            "url": self.url,
            "normalizedUrl": self.normalized_url,
            "pageType": self.page_type,
            "discoveredFrom": self.discovered_from,
            "anchorText": self.anchor_text,
            "reason": self.reason,
            "sourcePhase": self.source_phase,
        }


@dataclass
class UniversalCrawlJob:
    job_id: str
    seed_url: str
    normalized_seed_url: str
    source_type: str = "generic"
    status: str = "queued"
    phase: str = "classification"
    created_at: datetime = field(default_factory=_now)
    updated_at: datetime = field(default_factory=_now)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    listing_queue: list[UniversalQueuedUrl] = field(default_factory=list)
    detail_queue: list[UniversalQueuedUrl] = field(default_factory=list)
    pagination_queue: list[UniversalQueuedUrl] = field(default_factory=list)
    enrichment_queue: list[UniversalQueuedUrl] = field(default_factory=list)
    completed_urls: list[dict] = field(default_factory=list)
    failed_urls: list[dict] = field(default_factory=list)
    skipped_urls: list[dict] = field(default_factory=list)
    discovered_programme_candidates: list[dict] = field(default_factory=list)
    final_rows: list[dict] = field(default_factory=list)
    field_coverage: dict = field(default_factory=dict)
    diagnostics: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    phase_transitions: list[dict] = field(default_factory=list)
    _seen_urls: set[str] = field(default_factory=set)

    def touch(self) -> None:
        self.updated_at = _now()

    def start(self) -> None:
        if self.started_at is None:
            self.started_at = _now()
        self.status = "running"
        self.touch()

    def set_phase(self, phase: str, reason: str = "") -> None:
        if phase != self.phase:
            self.phase_transitions.append(
                {
                    "from": self.phase,
                    "to": phase,
                    "reason": reason,
                    "at": _iso(_now()),
                }
            )
        self.phase = phase
        self.touch()

    def enqueue(
        self,
        url: str,
        *,
        page_type: str = "unknown",
        discovered_from: str = "",
        anchor_text: str = "",
        reason: str = "",
        source_phase: str = "",
        queue_name: str = "",
    ) -> bool:
        normalized = normalize_universal_url(url, self.seed_url)
        if not normalized:
            return False
        if normalized in self._seen_urls:
            return False
        self._seen_urls.add(normalized)
        item = UniversalQueuedUrl(
            url=url,
            normalized_url=normalized,
            page_type=page_type or "unknown",
            discovered_from=discovered_from,
            anchor_text=anchor_text,
            reason=reason,
            source_phase=source_phase,
        )
        resolved_queue_name = queue_name or _queue_name_for_page_type(item.page_type)
        if resolved_queue_name == "skipped_urls":
            self.skipped_urls.append(
                {
                    "url": url,
                    "normalizedUrl": normalized,
                    "pageType": item.page_type,
                    "discoveredFrom": discovered_from,
                    "anchorText": anchor_text,
                    "reason": reason or f"not queued for {item.page_type}",
                    "sourcePhase": source_phase,
                }
            )
            self.touch()
            return True
        target = getattr(self, resolved_queue_name, None)
        if isinstance(target, list):
            target.append(item)
        else:
            self.skipped_urls.append(
                {
                    "url": url,
                    "normalizedUrl": normalized,
                    "pageType": item.page_type,
                    "reason": reason or f"not queued for {item.page_type}",
                }
            )
        self.touch()
        return True

    def enqueue_classified_url(
        self,
        url: str,
        *,
        anchor_text: str = "",
        title: str = "",
        h1: str = "",
        nearby_text: str = "",
        current_page_role: str = "",
        discovered_from: str = "",
        source_phase: str = "",
    ) -> tuple[bool, PageTypeClassification]:
        classification = classify_universal_page_type(
            url,
            anchor_text=anchor_text,
            title=title,
            h1=h1,
            nearby_text=nearby_text,
            current_page_role=current_page_role,
        )
        added = self.enqueue(
            url,
            page_type=classification.page_type,
            discovered_from=discovered_from,
            anchor_text=anchor_text,
            reason=classification.reason,
            source_phase=source_phase,
        )
        return added, classification

    def record_completed(self, url: str, *, phase: str, page_type: str = "") -> None:
        self.completed_urls.append(
            {
                "url": url,
                "normalizedUrl": normalize_universal_url(url, self.seed_url),
                "phase": phase,
                "pageType": page_type,
            }
        )
        self.touch()

    def record_failed(
        self,
        url: str,
        *,
        phase: str,
        reason: str,
        page_type: str = "",
    ) -> None:
        self.failed_urls.append(
            {
                "url": url,
                "normalizedUrl": normalize_universal_url(url, self.seed_url),
                "phase": phase,
                "pageType": page_type,
                "reason": reason,
            }
        )
        self.touch()

    def complete(self, status: str = "complete") -> None:
        self.status = status if status in UNIVERSAL_TERMINAL_STATUSES else "complete"
        self.set_phase("complete", "universal crawl job finished")
        self.completed_at = _now()
        self.touch()

    def queue_counts(self) -> dict:
        return {
            "listing": len(self.listing_queue),
            "pagination": len(self.pagination_queue),
            "detail": len(self.detail_queue),
            "enrichment": len(self.enrichment_queue),
            "completed": len(self.completed_urls),
            "failed": len(self.failed_urls),
            "skipped": len(self.skipped_urls),
        }

    def queue_payload(self, queue_name: str, limit: int = 50) -> list[dict]:
        queue = getattr(self, queue_name, [])
        if not isinstance(queue, list):
            return []
        return [item.as_dict() for item in queue[:limit]]

    def diagnostics_payload(self) -> dict:
        payload = {
            "jobId": self.job_id,
            "sourceType": self.source_type,
            "status": self.status,
            "phase": self.phase,
            "seedUrl": self.seed_url,
            "normalizedSeedUrl": self.normalized_seed_url,
            "createdAt": _iso(self.created_at),
            "updatedAt": _iso(self.updated_at),
            "startedAt": _iso(self.started_at),
            "completedAt": _iso(self.completed_at),
            "queueCounts": self.queue_counts(),
            "listingQueueLength": len(self.listing_queue),
            "paginationQueueLength": len(self.pagination_queue),
            "detailQueueLength": len(self.detail_queue),
            "enrichmentQueueLength": len(self.enrichment_queue),
            "listingQueue": self.queue_payload("listing_queue"),
            "paginationQueue": self.queue_payload("pagination_queue"),
            "detailQueue": self.queue_payload("detail_queue"),
            "enrichmentQueue": self.queue_payload("enrichment_queue"),
            "completedUrls": list(self.completed_urls),
            "failedUrls": list(self.failed_urls),
            "skippedUrls": list(self.skipped_urls),
            "discoveredProgrammeCandidates": list(
                self.discovered_programme_candidates
            ),
            "finalRows": list(self.final_rows),
            "fieldCoverage": dict(self.field_coverage),
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "phaseTransitions": list(self.phase_transitions),
        }
        payload.update(self.diagnostics)
        return payload


UNIVERSAL_JOBS: dict[str, UniversalCrawlJob] = {}


def cleanup_universal_jobs(now: Optional[datetime] = None) -> None:
    current = now or _now()
    expired = [
        job_id
        for job_id, job in UNIVERSAL_JOBS.items()
        if current - job.updated_at > UNIVERSAL_JOB_TTL
    ]
    for job_id in expired:
        UNIVERSAL_JOBS.pop(job_id, None)


def create_universal_job(
    seed_url: str,
    *,
    source_type: str = "generic",
) -> UniversalCrawlJob:
    cleanup_universal_jobs()
    normalized = normalize_universal_url(seed_url)
    job = UniversalCrawlJob(
        job_id=f"universal_{uuid.uuid4().hex[:12]}",
        seed_url=str(seed_url or ""),
        normalized_seed_url=normalized,
        source_type=source_type or "generic",
    )
    UNIVERSAL_JOBS[job.job_id] = job
    return job


def get_universal_job(job_id: str) -> Optional[UniversalCrawlJob]:
    cleanup_universal_jobs()
    return UNIVERSAL_JOBS.get(str(job_id or ""))


def cancel_universal_job(job_id: str) -> Optional[UniversalCrawlJob]:
    job = get_universal_job(job_id)
    if job is None:
        return None
    job.status = "cancelled"
    job.completed_at = _now()
    job.touch()
    return job


@dataclass
class UniversalRequestPacer:
    enabled: bool = True
    base_delay_ms: int = 0
    min_delay_ms: int = 0
    max_delay_ms: int = 3000
    jitter_ratio: float = 0.2
    request_count: int = 0
    retry_count: int = 0
    total_delay_ms: int = 0
    events: list[dict] = field(default_factory=list)
    last_request_by_domain: dict[str, float] = field(default_factory=dict)

    def _planned_delay_ms(self, domain: str) -> int:
        if not self.enabled:
            return 0
        base = max(0, int(self.base_delay_ms or 0))
        if base <= 0:
            return 0
        previous = self.last_request_by_domain.get(domain)
        if previous is None:
            return 0
        elapsed_ms = int((time.monotonic() - previous) * 1000)
        remaining = max(0, base - elapsed_ms)
        if remaining <= 0:
            return 0
        jitter_window = int(max(0, remaining * float(self.jitter_ratio or 0)))
        if jitter_window:
            remaining += random.randint(-jitter_window, jitter_window)
        if self.min_delay_ms:
            remaining = max(int(self.min_delay_ms), remaining)
        if self.max_delay_ms:
            remaining = min(int(self.max_delay_ms), remaining)
        return max(0, int(remaining))

    async def wait(
        self,
        url: str,
        *,
        phase: str,
        retry: bool = False,
        sleep: bool = True,
    ) -> int:
        domain = _url_domain(url)
        planned = self._planned_delay_ms(domain)
        applied = planned if self.enabled else 0
        if applied > 0 and sleep:
            await asyncio.sleep(applied / 1000)
        self.last_request_by_domain[domain] = time.monotonic()
        self.request_count += 1
        if retry:
            self.retry_count += 1
        self.total_delay_ms += applied
        self.events.append(
            {
                "phase": phase,
                "url": url,
                "domain": domain,
                "plannedDelayMs": planned,
                "delayAppliedMs": applied,
                "retry": bool(retry),
            }
        )
        return applied

    def diagnostics(self) -> dict:
        current_domain = ""
        if self.last_request_by_domain:
            current_domain = list(self.last_request_by_domain.keys())[-1]
        return {
            "enabled": bool(self.enabled),
            "currentDomain": current_domain,
            "requestCount": int(self.request_count or 0),
            "retryCount": int(self.retry_count or 0),
            "totalDelayAppliedMs": int(self.total_delay_ms or 0),
            "lastDelayAppliedMs": (
                int(self.events[-1]["delayAppliedMs"]) if self.events else 0
            ),
            "events": list(self.events[-50:]),
        }
