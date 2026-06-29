"""
Slow, resumable UCAS background job runner.

This module is intentionally UCAS-specific. It reuses the deterministic UCAS
static parser/fetch helpers, but keeps state between requests so a provider
scrape can pause on UCAS rate limits instead of hammering the site inside one
normal /crawl request.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import random
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import parse_qsl, urlparse

import httpx

from config import (
    UCAS_DELAY_DECREASE_FACTOR,
    UCAS_DELAY_INCREASE_FACTOR,
    UCAS_FEE_DELAY_MAX_SECONDS,
    UCAS_FEE_DELAY_MIN_SECONDS,
    UCAS_FEE_DELAY_START_SECONDS,
    UCAS_JOB_CHECKPOINT_DIR,
    UCAS_JOB_CHECKPOINTING_ENABLED,
    UCAS_JOB_BACKOFF_SECONDS,
    UCAS_JOB_BETWEEN_PHASE_DELAY_SECONDS,
    UCAS_JOB_DETAIL_CONCURRENCY,
    UCAS_JOB_MAX_COURSES,
    UCAS_JOB_MAX_PAGES,
    UCAS_JOB_MAX_RETRIES_PER_URL,
    UCAS_LISTING_CONCURRENCY,
    UCAS_LISTING_DELAY_MAX_SECONDS,
    UCAS_LISTING_DELAY_MIN_SECONDS,
    UCAS_LISTING_DELAY_START_SECONDS,
    UCAS_REQUEST_TIMEOUT,
    UCAS_SUCCESS_STREAK_TO_SPEED_UP,
)
from processing.ucas import (
    UcasCourseRecord,
    UcasFeeData,
    build_ucas_page_url,
    fetch_ucas_document,
    initial_ucas_page,
    is_ucas_url,
    normalize_ucas_course_url,
    normalize_ucas_listing_seed_url,
    parse_ucas_detail_page,
    parse_ucas_fee_page,
    parse_ucas_listing_page,
    ucas_seed_type,
)


UCAS_JOB_FINAL_FEE_STATUSES = {
    "fee_found",
    "international_fee_found",
    "same_across_listed_regions",
    "home_fee_fallback",
    "no_fee_provided",
    "option_required",
    "fee_tbc",
    "fee_table_present_no_amount",
    "no_fee_amount_supplied",
}
UCAS_JOB_TERMINAL_STATUSES = {"complete", "partial", "failed", "cancelled"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def _backoff_seconds(attempt_number: int) -> float:
    values = list(UCAS_JOB_BACKOFF_SECONDS or [15, 35, 60])
    index = min(max(0, attempt_number - 1), len(values) - 1)
    high = min(60.0, max(0.0, float(values[index])))
    default_lows = [10.0, 25.0, 45.0]
    low = min(high, default_lows[min(index, len(default_lows) - 1)])
    return random.uniform(low, high) if high > low else high


def _retry_delay_seconds(exc: Exception, attempt_number: int) -> float:
    retry_after = getattr(exc, "retry_after_seconds", None)
    if retry_after is not None:
        try:
            return max(0.0, float(retry_after))
        except (TypeError, ValueError):
            pass
    return _backoff_seconds(attempt_number)


def _is_rate_limit_error(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    return bool(
        getattr(exc, "security_detected", False)
        or status in {403, 429}
    )


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return min(maximum, max(minimum, float(value)))


def _random_delay(current: float, minimum: float, maximum: float) -> float:
    lower = max(minimum, min(float(current), maximum) * 0.85)
    upper = min(maximum, max(float(current), minimum) * 1.15)
    if upper <= lower:
        return lower
    return random.uniform(lower, upper)


def _url_key(url: str) -> str:
    return str(url or "").strip().lower()


def _listing_page_number(url: str) -> int:
    return initial_ucas_page(str(url or ""))


def _query_items_without_page(url: str) -> list[tuple[str, str]]:
    return [
        (str(key), str(value))
        for key, value in parse_qsl(
            urlparse(str(url or "")).query,
            keep_blank_values=True,
        )
        if key.lower() != "page"
    ]


def _filters_preserved(original_url: str, generated_url: str) -> bool:
    return sorted(_query_items_without_page(original_url)) == sorted(
        _query_items_without_page(generated_url)
    )


def _provider_filter_items(url: str) -> list[tuple[str, str]]:
    items = []
    for key, value in _query_items_without_page(url):
        key_l = key.lower()
        if (
            "provider" in key_l
            or "university" in key_l
            or "institution" in key_l
        ):
            items.append((key, value))
    return items


def _provider_filter_preserved(
    original_url: str,
    generated_url: str,
) -> Optional[bool]:
    original_items = sorted(_provider_filter_items(original_url))
    if not original_items:
        return None
    return original_items == sorted(_provider_filter_items(generated_url))


def _listing_url_context(seed_url: str, normalized_seed_url: str, url: str) -> dict:
    return {
        "originalSeedUrl": seed_url,
        "normalizedSeedUrl": normalized_seed_url,
        "listingUrl": url,
        "allOriginalFiltersPreserved": _filters_preserved(seed_url, url),
        "providerFilterPreserved": _provider_filter_preserved(seed_url, url),
        "coursesBetaUsed": "/explore/search/courses-beta"
        in (urlparse(str(url or "")).path or ""),
    }


def _delete_ucas_job_checkpoint(job_id: str) -> None:
    if not UCAS_JOB_CHECKPOINTING_ENABLED:
        return
    for path in (_checkpoint_path(job_id), f"{_checkpoint_path(job_id)}.tmp"):
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass


def _checkpoint_dir() -> str:
    return os.path.abspath(str(UCAS_JOB_CHECKPOINT_DIR or ".ucas_jobs"))


def _checkpoint_path(job_id: str) -> str:
    return os.path.join(_checkpoint_dir(), f"{job_id}.json")


def _fee_from_dict(payload: object) -> UcasFeeData:
    if not isinstance(payload, dict):
        return UcasFeeData()
    allowed = {item.name for item in fields(UcasFeeData)}
    return UcasFeeData(
        **{key: value for key, value in payload.items() if key in allowed}
    )


def _row_from_dict(payload: object) -> UcasCourseRecord:
    if not isinstance(payload, dict):
        return UcasCourseRecord()
    allowed = {item.name for item in fields(UcasCourseRecord)}
    data = {key: value for key, value in payload.items() if key in allowed}
    data["fee"] = _fee_from_dict(payload.get("fee"))
    return UcasCourseRecord(**data)


def _mark_fee_queue_not_attempted_due_to_rate_limit(
    job: "UcasJob",
    *,
    reason: str,
) -> None:
    marked = 0
    for url in list(job.fee_queue):
        row = job.row_for_url(url)
        if row is None:
            continue
        if row.fee.fee_status in UCAS_JOB_FINAL_FEE_STATUSES:
            continue
        row.fee_fetch_status = "skipped"
        row.fee = UcasFeeData(
            fee_status="fee_not_attempted_due_to_rate_limit",
            fee_notes=reason,
            parser_warnings=[reason],
        )
        marked += 1
    job.fee_skipped_count = max(job.fee_skipped_count, marked)


@dataclass
class UcasJob:
    job_id: str
    seed_url: str
    normalized_seed_url: str
    status: str = "queued"
    phase: str = "listing"
    created_at: datetime = field(default_factory=_now)
    updated_at: datetime = field(default_factory=_now)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    expected_result_count: Optional[int] = None
    expected_total_pages: Optional[int] = None
    listing_pages_attempted: int = 0
    listing_pages_fetched: int = 0
    listing_pages_completed: int = 0
    current_listing_page: int = 1
    current_listing_url: str = ""
    next_listing_url: str = ""
    listing_queue: list[str] = field(default_factory=list)
    completed_listing_urls: set[str] = field(default_factory=set)
    course_rows: list[UcasCourseRecord] = field(default_factory=list)
    unique_course_urls: set[str] = field(default_factory=set)
    fee_queue: list[str] = field(default_factory=list)
    current_fee_url: str = ""
    fee_attempted_count: int = 0
    fee_completed_count: int = 0
    fee_failed_count: int = 0
    fee_skipped_count: int = 0
    rate_limited_count: int = 0
    last_rate_limit_url: str = ""
    last_rate_limit_status: Optional[int] = None
    last_rate_limit_at: Optional[datetime] = None
    next_retry_at: Optional[datetime] = None
    last_successful_request_at: Optional[datetime] = None
    listing_retry_counts: dict[str, int] = field(default_factory=dict)
    fee_retry_counts: dict[str, int] = field(default_factory=dict)
    listing_page_stats: list[dict] = field(default_factory=list)
    fee_page_stats: list[dict] = field(default_factory=list)
    completed_fee_urls: set[str] = field(default_factory=set)
    fee_cache: dict[str, UcasFeeData] = field(default_factory=dict)
    current_listing_delay_seconds: float = UCAS_LISTING_DELAY_START_SECONDS
    current_fee_delay_seconds: float = UCAS_FEE_DELAY_START_SECONDS
    success_streak: int = 0
    delay_adjustment_reason: str = "initial"
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    diagnostics: dict = field(default_factory=dict)
    cancel_requested: bool = False
    last_listing_url: str = ""
    _between_phase_delay_done: bool = False

    def touch(self) -> None:
        self.updated_at = _now()
        save_ucas_job_checkpoint(self)

    def row_for_url(self, url: str) -> Optional[UcasCourseRecord]:
        normalized = normalize_ucas_course_url(url)
        for row in self.course_rows:
            if normalize_ucas_course_url(row.program_url) == normalized:
                return row
        return None

    def estimated_remaining_seconds(self) -> Optional[int]:
        remaining_pages = 0
        if self.phase == "listing" and self.expected_total_pages:
            remaining_pages = max(
                0,
                int(self.expected_total_pages) - int(self.listing_pages_fetched),
            )
        remaining_fees = len(self.fee_queue)
        estimate = (
            remaining_pages * float(self.current_listing_delay_seconds)
            + remaining_fees * float(self.current_fee_delay_seconds)
        )
        if self.next_retry_at and self.next_retry_at > _now():
            estimate += (self.next_retry_at - _now()).total_seconds()
        return max(0, int(estimate)) if estimate else 0

    def status_payload(self) -> dict:
        return {
            "job_id": self.job_id,
            "seed_url": self.seed_url,
            "normalized_seed_url": self.normalized_seed_url,
            "status": self.status,
            "phase": self.phase,
            "created_at": _iso(self.created_at) or "",
            "updated_at": _iso(self.updated_at) or "",
            "started_at": _iso(self.started_at),
            "completed_at": _iso(self.completed_at),
            "expected_result_count": self.expected_result_count,
            "expected_total_pages": self.expected_total_pages,
            "listing_pages_attempted": self.listing_pages_attempted,
            "listing_pages_fetched": self.listing_pages_fetched,
            "listing_pages_completed": self.listing_pages_completed,
            "current_listing_page": self.current_listing_page,
            "current_listing_url": self.current_listing_url,
            "next_listing_url": self.next_listing_url,
            "listing_queue_size": len(self.listing_queue),
            "listing_queue": list(self.listing_queue),
            "completed_listing_urls": sorted(self.completed_listing_urls),
            "rows_collected": len(self.course_rows),
            "unique_course_urls": len(self.unique_course_urls),
            "fee_queue_size": len(self.fee_queue),
            "current_fee_url": self.current_fee_url,
            "fee_attempted_count": self.fee_attempted_count,
            "fee_completed_count": self.fee_completed_count,
            "fee_failed_count": self.fee_failed_count,
            "fee_remaining_count": len(self.fee_queue),
            "fee_skipped_count": self.fee_skipped_count,
            "rate_limited_count": self.rate_limited_count,
            "last_rate_limit_url": self.last_rate_limit_url,
            "last_rate_limit_status": self.last_rate_limit_status,
            "last_rate_limit_at": _iso(self.last_rate_limit_at),
            "next_retry_at": _iso(self.next_retry_at),
            "last_successful_request_at": _iso(self.last_successful_request_at),
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "diagnostics": self.build_diagnostics(),
        }

    def build_diagnostics(self) -> dict:
        complete = self.is_complete()
        waiting = bool(
            self.status == "waiting"
            or (
                self.next_retry_at is not None
                and self.next_retry_at > _now()
                and self.status in {"waiting", "rate_limited"}
            )
        )
        ucas_rate_limited = bool(
            self.diagnostics.get("ucasRateLimited")
            or self.status in {"waiting", "rate_limited"}
            or self.last_rate_limit_at is not None
        )
        current_listing_url = (
            self.current_listing_url
            or self.next_listing_url
            or (self.listing_queue[0] if self.listing_queue else "")
        )
        current_delay = (
            self.current_listing_delay_seconds
            if self.phase == "listing"
            else self.current_fee_delay_seconds
        )
        fee_pending = sum(
            1
            for row in self.course_rows
            if row.fee.fee_status == "fee_rate_limited_pending"
        )
        fee_not_attempted_due_to_rate_limit = sum(
            1
            for row in self.course_rows
            if row.fee.fee_status == "fee_not_attempted_due_to_rate_limit"
        )
        fee_details_fetched = sum(
            1
            for stat in self.fee_page_stats
            if stat.get("fetchStatus") == "fetched"
        )
        payload = {
            "ucasMode": True,
            "ucasDetected": True,
            "ucasJobMode": True,
            "staticOnly": True,
            "llmUsed": False,
            "playwrightUsed": False,
            "seedUrl": self.seed_url,
            "normalizedSeedUrl": self.normalized_seed_url,
            "jobId": self.job_id,
            "jobStatus": self.status,
            "jobPhase": self.phase,
            "status": self.status,
            "phase": self.phase,
            "ucasSeedType": ucas_seed_type(self.seed_url),
            "ucasComplete": complete,
            "partial": not complete,
            "waiting": waiting,
            "ucasRateLimited": ucas_rate_limited,
            "expectedResultCount": self.expected_result_count,
            "expectedTotalPages": self.expected_total_pages,
            "rowsCollected": len(self.course_rows),
            "rowsOutput": len(self.course_rows),
            "uniqueCourses": len(self.unique_course_urls),
            "listingPagesAttempted": self.listing_pages_attempted,
            "listingPagesFetched": self.listing_pages_fetched,
            "listingPagesCompleted": self.listing_pages_completed,
            "listingPagesParsed": self.listing_pages_fetched,
            "currentListingPage": self.current_listing_page,
            "currentListingUrl": current_listing_url,
            "nextListingUrl": self.next_listing_url,
            "listingQueueLength": len(self.listing_queue),
            "listingQueueSize": len(self.listing_queue),
            "listingQueue": list(self.listing_queue),
            "completedListingUrls": sorted(self.completed_listing_urls),
            "feeQueueLength": len(self.fee_queue),
            "feeQueueSize": len(self.fee_queue),
            "feeQueue": list(self.fee_queue),
            "currentFeeUrl": self.current_fee_url,
            "feeDetailsAttempted": self.fee_attempted_count,
            "feeDetailsFetched": fee_details_fetched,
            "feeDetailsCompleted": self.fee_completed_count,
            "feeDetailsFailed": self.fee_failed_count,
            "feeDetailsSkipped": self.fee_skipped_count,
            "feeDetailsRemaining": len(self.fee_queue),
            "configuredDetailConcurrency": int(UCAS_JOB_DETAIL_CONCURRENCY),
            "feeFetchFailedCount": self.fee_failed_count,
            "feeParseFailedCount": sum(
                1
                for row in self.course_rows
                if row.fee.fee_status == "fee_parse_failed"
            ),
            "feeFetchSkippedDueToRateLimitCount": (
                fee_not_attempted_due_to_rate_limit
            ),
            "feeRateLimitedPendingCount": fee_pending,
            "feeNotAttemptedDueToRateLimitCount": (
                fee_not_attempted_due_to_rate_limit
            ),
            "rateLimitedCount": self.rate_limited_count,
            "lastRateLimitUrl": self.last_rate_limit_url,
            "lastRateLimitStatus": self.last_rate_limit_status,
            "lastRateLimitAt": _iso(self.last_rate_limit_at),
            "rateLimitHttpStatus": self.last_rate_limit_status,
            "rateLimitAttemptCount": self.rate_limited_count,
            "nextRetryAt": _iso(self.next_retry_at),
            "lastSuccessfulRequestAt": _iso(self.last_successful_request_at),
            "currentDelaySeconds": current_delay,
            "currentListingDelay": self.current_listing_delay_seconds,
            "currentListingDelaySeconds": self.current_listing_delay_seconds,
            "currentFeeDelay": self.current_fee_delay_seconds,
            "currentFeeDelaySeconds": self.current_fee_delay_seconds,
            "successStreak": self.success_streak,
            "delayAdjustmentReason": self.delay_adjustment_reason,
            "retryCountForCurrentUrl": int(
                (
                    self.listing_retry_counts.get(self.next_listing_url, 0)
                    if self.phase == "listing"
                    else self.fee_retry_counts.get(self.current_fee_url, 0)
                )
                or 0
            ),
            "estimatedRemainingSeconds": self.estimated_remaining_seconds(),
            "configuredListingConcurrency": int(UCAS_LISTING_CONCURRENCY),
            "listingPageStats": list(self.listing_page_stats),
            "feePageStats": list(self.fee_page_stats),
            "warnings": list(self.warnings),
            "errors": list(self.errors),
        }
        payload.update(self.diagnostics)
        return payload

    def is_complete(self) -> bool:
        if self.phase != "complete" or self.status != "complete":
            return False
        if (
            self.expected_result_count is not None
            and len(self.unique_course_urls) != self.expected_result_count
        ):
            return False
        return all(
            row.fee.fee_status in UCAS_JOB_FINAL_FEE_STATUSES
            for row in self.course_rows
        )

    def results_payload(self) -> dict:
        catalog_rows = [row.to_catalog_row() for row in self.course_rows]
        programme_rows = [row.to_programme_row() for row in self.course_rows]
        complete = self.is_complete()
        return {
            "job_id": self.job_id,
            "status": self.status,
            "phase": self.phase,
            "seedUrl": self.seed_url,
            "extractionMode": "catalog",
            "catalogRows": catalog_rows,
            "catalogRowCount": len(catalog_rows),
            "programmes": programme_rows,
            "programmeCount": len(programme_rows),
            "programs": programme_rows,
            "programCount": len(programme_rows),
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "source": "ucas static deterministic background job",
            "partial": not complete,
            "ucasMode": True,
            "ucasDetected": True,
            "ucasComplete": complete,
            "staticOnly": True,
            "llmUsed": False,
            "playwrightUsed": False,
            "ucasDiagnostics": self.build_diagnostics(),
        }


_jobs: dict[str, UcasJob] = {}
_tasks: dict[str, asyncio.Task] = {}


def _job_to_checkpoint(job: UcasJob) -> dict:
    return {
        "job_id": job.job_id,
        "seed_url": job.seed_url,
        "normalized_seed_url": job.normalized_seed_url,
        "status": job.status,
        "phase": job.phase,
        "created_at": _iso(job.created_at),
        "updated_at": _iso(job.updated_at),
        "started_at": _iso(job.started_at),
        "completed_at": _iso(job.completed_at),
        "expected_result_count": job.expected_result_count,
        "expected_total_pages": job.expected_total_pages,
        "listing_pages_attempted": job.listing_pages_attempted,
        "listing_pages_fetched": job.listing_pages_fetched,
        "listing_pages_completed": job.listing_pages_completed,
        "current_listing_page": job.current_listing_page,
        "current_listing_url": job.current_listing_url,
        "next_listing_url": job.next_listing_url,
        "listing_queue": list(job.listing_queue),
        "completed_listing_urls": sorted(job.completed_listing_urls),
        "course_rows": [asdict(row) for row in job.course_rows],
        "unique_course_urls": sorted(job.unique_course_urls),
        "fee_queue": list(job.fee_queue),
        "current_fee_url": job.current_fee_url,
        "fee_attempted_count": job.fee_attempted_count,
        "fee_completed_count": job.fee_completed_count,
        "fee_failed_count": job.fee_failed_count,
        "fee_skipped_count": job.fee_skipped_count,
        "rate_limited_count": job.rate_limited_count,
        "last_rate_limit_url": job.last_rate_limit_url,
        "last_rate_limit_status": job.last_rate_limit_status,
        "last_rate_limit_at": _iso(job.last_rate_limit_at),
        "next_retry_at": _iso(job.next_retry_at),
        "last_successful_request_at": _iso(job.last_successful_request_at),
        "listing_retry_counts": dict(job.listing_retry_counts),
        "fee_retry_counts": dict(job.fee_retry_counts),
        "listing_page_stats": list(job.listing_page_stats),
        "fee_page_stats": list(job.fee_page_stats),
        "completed_fee_urls": sorted(job.completed_fee_urls),
        "fee_cache": {
            url: asdict(fee) for url, fee in job.fee_cache.items()
        },
        "current_listing_delay_seconds": job.current_listing_delay_seconds,
        "current_fee_delay_seconds": job.current_fee_delay_seconds,
        "success_streak": job.success_streak,
        "delay_adjustment_reason": job.delay_adjustment_reason,
        "warnings": list(job.warnings),
        "errors": list(job.errors),
        "diagnostics": dict(job.diagnostics),
        "cancel_requested": job.cancel_requested,
        "last_listing_url": job.last_listing_url,
        "_between_phase_delay_done": job._between_phase_delay_done,
    }


def _parse_dt(value: object) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except ValueError:
        return None


def _job_from_checkpoint(payload: dict) -> UcasJob:
    job = UcasJob(
        job_id=str(payload["job_id"]),
        seed_url=str(payload["seed_url"]),
        normalized_seed_url=str(payload.get("normalized_seed_url", "")),
        status=str(payload.get("status", "queued")),
        phase=str(payload.get("phase", "listing")),
        created_at=_parse_dt(payload.get("created_at")) or _now(),
        updated_at=_parse_dt(payload.get("updated_at")) or _now(),
        started_at=_parse_dt(payload.get("started_at")),
        completed_at=_parse_dt(payload.get("completed_at")),
        expected_result_count=payload.get("expected_result_count"),
        expected_total_pages=payload.get("expected_total_pages"),
        listing_pages_attempted=int(payload.get("listing_pages_attempted", 0) or 0),
        listing_pages_fetched=int(payload.get("listing_pages_fetched", 0) or 0),
        listing_pages_completed=int(payload.get("listing_pages_completed", 0) or 0),
        current_listing_page=int(payload.get("current_listing_page", 1) or 1),
        current_listing_url=str(payload.get("current_listing_url", "") or ""),
        next_listing_url=str(payload.get("next_listing_url", "") or ""),
        listing_queue=list(payload.get("listing_queue", []) or []),
        completed_listing_urls=set(
            payload.get("completed_listing_urls", []) or []
        ),
        course_rows=[
            _row_from_dict(row) for row in payload.get("course_rows", []) or []
        ],
        unique_course_urls=set(payload.get("unique_course_urls", []) or []),
        fee_queue=list(payload.get("fee_queue", []) or []),
        current_fee_url=str(payload.get("current_fee_url", "") or ""),
        fee_attempted_count=int(payload.get("fee_attempted_count", 0) or 0),
        fee_completed_count=int(payload.get("fee_completed_count", 0) or 0),
        fee_failed_count=int(payload.get("fee_failed_count", 0) or 0),
        fee_skipped_count=int(payload.get("fee_skipped_count", 0) or 0),
        rate_limited_count=int(payload.get("rate_limited_count", 0) or 0),
        last_rate_limit_url=str(payload.get("last_rate_limit_url", "") or ""),
        last_rate_limit_status=payload.get("last_rate_limit_status"),
        last_rate_limit_at=_parse_dt(payload.get("last_rate_limit_at")),
        next_retry_at=_parse_dt(payload.get("next_retry_at")),
        last_successful_request_at=_parse_dt(
            payload.get("last_successful_request_at")
        ),
        listing_retry_counts=dict(payload.get("listing_retry_counts", {}) or {}),
        fee_retry_counts=dict(payload.get("fee_retry_counts", {}) or {}),
        listing_page_stats=list(payload.get("listing_page_stats", []) or []),
        fee_page_stats=list(payload.get("fee_page_stats", []) or []),
        completed_fee_urls=set(payload.get("completed_fee_urls", []) or []),
        fee_cache={
            str(url): _fee_from_dict(fee)
            for url, fee in (payload.get("fee_cache", {}) or {}).items()
        },
        current_listing_delay_seconds=float(
            payload.get(
                "current_listing_delay_seconds",
                UCAS_LISTING_DELAY_START_SECONDS,
            )
            or UCAS_LISTING_DELAY_START_SECONDS
        ),
        current_fee_delay_seconds=float(
            payload.get(
                "current_fee_delay_seconds",
                UCAS_FEE_DELAY_START_SECONDS,
            )
            or UCAS_FEE_DELAY_START_SECONDS
        ),
        success_streak=int(payload.get("success_streak", 0) or 0),
        delay_adjustment_reason=str(
            payload.get("delay_adjustment_reason", "checkpoint_loaded")
        ),
        warnings=list(payload.get("warnings", []) or []),
        errors=list(payload.get("errors", []) or []),
        diagnostics=dict(payload.get("diagnostics", {}) or {}),
        cancel_requested=bool(payload.get("cancel_requested", False)),
        last_listing_url=str(payload.get("last_listing_url", "") or ""),
        _between_phase_delay_done=bool(
            payload.get("_between_phase_delay_done", False)
        ),
    )
    if not job.unique_course_urls:
        job.unique_course_urls = {
            normalize_ucas_course_url(row.program_url)
            for row in job.course_rows
            if row.program_url
        }
    if job.phase == "listing" and not job.listing_queue and job.next_listing_url:
        job.listing_queue = [job.next_listing_url]
    if job.phase == "listing" and job.listing_queue:
        job.next_listing_url = job.listing_queue[0]
        job.current_listing_url = job.next_listing_url
        job.current_listing_page = _listing_page_number(job.next_listing_url)
    return job


def save_ucas_job_checkpoint(job: UcasJob) -> None:
    if not UCAS_JOB_CHECKPOINTING_ENABLED:
        return
    try:
        os.makedirs(_checkpoint_dir(), exist_ok=True)
        path = _checkpoint_path(job.job_id)
        tmp_path = f"{path}.tmp"
        job.diagnostics["checkpointPath"] = path
        job.diagnostics["checkpointSavedAt"] = _iso(job.updated_at)
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(_job_to_checkpoint(job), handle, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception as exc:
        message = f"UCAS job checkpoint save failed: {str(exc)[:200]}"
        if message not in job.warnings:
            job.warnings.append(message)


def load_ucas_job_checkpoint(job_id: str) -> Optional[UcasJob]:
    if not UCAS_JOB_CHECKPOINTING_ENABLED:
        return None
    path = _checkpoint_path(str(job_id))
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    job = _job_from_checkpoint(payload)
    _jobs[job.job_id] = job
    return job


def reset_ucas_jobs_for_tests() -> None:
    for task in list(_tasks.values()):
        task.cancel()
    _tasks.clear()
    _jobs.clear()
    if UCAS_JOB_CHECKPOINTING_ENABLED:
        try:
            if os.path.isdir(_checkpoint_dir()):
                for name in os.listdir(_checkpoint_dir()):
                    if name.endswith(".json") or name.endswith(".json.tmp"):
                        os.remove(os.path.join(_checkpoint_dir(), name))
        except OSError:
            pass


def create_ucas_job(seed_url: str) -> UcasJob:
    seed = str(seed_url)
    if not is_ucas_url(seed):
        raise ValueError("URL is not a supported UCAS URL.")
    seed_type = ucas_seed_type(seed)
    if seed_type == "provider_search":
        raise ValueError(
            "UCAS provider-directory search URLs are not course listings."
        )
    normalized = (
        normalize_ucas_listing_seed_url(seed)
        if seed_type == "listing"
        else normalize_ucas_course_url(seed)
    )
    job = UcasJob(
        job_id=str(uuid.uuid4()),
        seed_url=seed,
        normalized_seed_url=normalized,
        current_listing_url=normalized if seed_type == "listing" else "",
        next_listing_url=normalized if seed_type == "listing" else "",
        listing_queue=[normalized] if seed_type == "listing" else [],
        phase="listing" if seed_type == "listing" else "fee",
    )
    if seed_type == "detail":
        row = UcasCourseRecord(
            program_url=normalized,
            detail_url=normalized,
            fee_fetch_status="queued",
            fee=UcasFeeData(
                fee_status="fee_rate_limited_pending",
                fee_notes="UCAS fee detail fetch queued for background job.",
            ),
        )
        job.course_rows.append(row)
        job.unique_course_urls.add(normalized)
        job.fee_queue.append(normalized)
    _jobs[job.job_id] = job
    save_ucas_job_checkpoint(job)
    return job


def get_ucas_job(job_id: str) -> Optional[UcasJob]:
    return _jobs.get(str(job_id)) or load_ucas_job_checkpoint(str(job_id))


def cancel_ucas_job(job_id: str) -> Optional[UcasJob]:
    job = get_ucas_job(job_id)
    if not job:
        return None
    job.cancel_requested = True
    job.status = "cancelled"
    job.completed_at = _now()
    job.touch()
    _delete_ucas_job_checkpoint(job.job_id)
    task = _tasks.pop(job.job_id, None)
    if task and not task.done():
        task.cancel()
    return job


def schedule_ucas_job(job_id: str) -> Optional[asyncio.Task]:
    job = get_ucas_job(job_id)
    if not job:
        return None
    existing = _tasks.get(job_id)
    if existing and not existing.done():
        return existing
    task = asyncio.create_task(
        run_ucas_job(job, auto_wait=True, enable_delays=True)
    )
    _tasks[job_id] = task
    return task


async def _sleep(seconds: float, *, enable_delays: bool) -> None:
    if enable_delays and seconds > 0:
        await asyncio.sleep(seconds)


def _planned_delay(job: UcasJob, phase: str) -> float:
    if phase == "listing":
        return _random_delay(
            job.current_listing_delay_seconds,
            UCAS_LISTING_DELAY_MIN_SECONDS,
            UCAS_LISTING_DELAY_MAX_SECONDS,
        )
    return _random_delay(
        job.current_fee_delay_seconds,
        UCAS_FEE_DELAY_MIN_SECONDS,
        UCAS_FEE_DELAY_MAX_SECONDS,
    )


def _record_successful_request(job: UcasJob, phase: str) -> None:
    job.last_successful_request_at = _now()
    job.success_streak += 1
    job.diagnostics["waiting"] = False
    threshold = max(1, int(UCAS_SUCCESS_STREAK_TO_SPEED_UP))
    if job.success_streak % threshold != 0:
        job.delay_adjustment_reason = f"{phase}_success"
        return
    if phase == "listing":
        job.current_listing_delay_seconds = _clamp(
            job.current_listing_delay_seconds * float(UCAS_DELAY_DECREASE_FACTOR),
            UCAS_LISTING_DELAY_MIN_SECONDS,
            UCAS_LISTING_DELAY_MAX_SECONDS,
        )
    else:
        job.current_fee_delay_seconds = _clamp(
            job.current_fee_delay_seconds * float(UCAS_DELAY_DECREASE_FACTOR),
            UCAS_FEE_DELAY_MIN_SECONDS,
            UCAS_FEE_DELAY_MAX_SECONDS,
        )
    job.delay_adjustment_reason = f"{phase}_success_streak_speed_up"


def _record_rate_limit_pacing(job: UcasJob, phase: str) -> None:
    job.success_streak = 0
    if phase == "listing":
        job.current_listing_delay_seconds = _clamp(
            job.current_listing_delay_seconds * float(UCAS_DELAY_INCREASE_FACTOR),
            UCAS_LISTING_DELAY_MIN_SECONDS,
            UCAS_LISTING_DELAY_MAX_SECONDS,
        )
    else:
        job.current_fee_delay_seconds = _clamp(
            job.current_fee_delay_seconds * float(UCAS_DELAY_INCREASE_FACTOR),
            UCAS_FEE_DELAY_MIN_SECONDS,
            UCAS_FEE_DELAY_MAX_SECONDS,
        )
    job.delay_adjustment_reason = f"{phase}_rate_limit_slow_down"


def _set_waiting_for_rate_limit(
    job: UcasJob,
    *,
    phase: str,
    url: str,
    exc: Exception,
    retry_counts: dict[str, int],
) -> None:
    attempt_number = int(retry_counts.get(url, 0) or 0) + 1
    retry_counts[url] = attempt_number
    delay_seconds = _retry_delay_seconds(exc, attempt_number)
    detected_at = _now()
    _record_rate_limit_pacing(job, phase)
    job.rate_limited_count += 1
    job.last_rate_limit_url = url
    job.last_rate_limit_status = getattr(exc, "status_code", None)
    job.last_rate_limit_at = detected_at
    job.next_retry_at = detected_at + timedelta(seconds=delay_seconds)
    job.phase = phase
    if phase == "listing":
        job.current_listing_url = url
        job.next_listing_url = url
        if not _listing_queue_contains(job, url):
            job.listing_queue.insert(0, url)
        job.current_listing_page = _listing_page_number(url)
        job.diagnostics["paginationBlocked"] = True
        job.diagnostics["paginationStoppedReason"] = (
            "rate_limited_waiting_for_retry"
        )
    else:
        job.current_fee_url = url
    job.status = (
        "waiting"
        if attempt_number < max(1, int(UCAS_JOB_MAX_RETRIES_PER_URL))
        else "rate_limited"
    )
    job.diagnostics["rateLimitFirstDetectedAtPhase"] = (
        job.diagnostics.get("rateLimitFirstDetectedAtPhase") or phase
    )
    job.diagnostics["rateLimitFirstUrl"] = (
        job.diagnostics.get("rateLimitFirstUrl") or url
    )
    job.diagnostics["rateLimitRetryAfter"] = getattr(
        exc,
        "retry_after_seconds",
        None,
    )
    job.diagnostics["rateLimitAttemptForUrl"] = attempt_number
    job.diagnostics["rateLimitAttemptCount"] = job.rate_limited_count
    job.diagnostics["rateLimitBackoffSeconds"] = delay_seconds
    job.diagnostics["rateLimitBackoffApplied"] = delay_seconds > 0
    job.diagnostics["rateLimitHttpStatus"] = getattr(exc, "status_code", None)
    job.diagnostics["ucasRateLimited"] = True
    job.diagnostics["waiting"] = True
    job.diagnostics["nextRetryAt"] = _iso(job.next_retry_at)
    if phase == "fee":
        job.diagnostics["feePhaseStoppedReason"] = (
            "rate_limited_waiting_for_retry"
            if job.status == "waiting"
            else "rate_limited_max_retries"
        )
        if job.status == "rate_limited":
            _mark_fee_queue_not_attempted_due_to_rate_limit(
                job,
                reason=(
                    "UCAS fee phase stopped after repeated rate-limit or "
                    "security responses. Resume the job later to retry the "
                    "pending URL."
                ),
            )
    message = (
        f"UCAS {phase} URL rate-limited on attempt {attempt_number}: {url}"
    )
    if message not in job.warnings:
        job.warnings.append(message)
    job.touch()


def _sync_listing_head(job: UcasJob) -> None:
    if job.phase == "listing" and job.listing_queue:
        job.next_listing_url = job.listing_queue[0]
        job.current_listing_url = job.next_listing_url
        job.current_listing_page = _listing_page_number(job.next_listing_url)
        return
    if job.phase != "listing" or not job.listing_queue:
        job.next_listing_url = ""
        if job.phase != "listing":
            job.current_listing_url = ""


def _listing_queue_contains(job: UcasJob, url: str) -> bool:
    key = _url_key(url)
    return any(_url_key(item) == key for item in job.listing_queue)


def _enqueue_listing_page(job: UcasJob, page_number: int) -> bool:
    if page_number < 1:
        return False
    url = build_ucas_page_url(job.normalized_seed_url, page_number)
    key = _url_key(url)
    if key in {_url_key(item) for item in job.completed_listing_urls}:
        return False
    if _listing_queue_contains(job, url):
        return False
    job.listing_queue.append(url)
    return True


def _mark_listing_complete(job: UcasJob, url: str) -> None:
    key = _url_key(url)
    job.completed_listing_urls.add(url)
    if job.listing_queue and _url_key(job.listing_queue[0]) == key:
        job.listing_queue.pop(0)
        return
    job.listing_queue = [
        queued for queued in job.listing_queue if _url_key(queued) != key
    ]


def _stop_listing_with_partial(
    job: UcasJob,
    *,
    reason: str,
    warning: str = "",
) -> None:
    if job.listing_queue:
        job.diagnostics["unprocessedListingQueueAtStop"] = list(job.listing_queue)
    job.listing_queue.clear()
    job.next_listing_url = ""
    job.current_listing_url = ""
    job.phase = "fee"
    job.diagnostics["listingIncomplete"] = True
    job.diagnostics["paginationStoppedReason"] = reason
    if warning and warning not in job.warnings:
        job.warnings.append(warning)


async def _fetch_listing_step(
    job: UcasJob,
    client: httpx.AsyncClient,
    *,
    enable_delays: bool,
) -> None:
    if job.phase == "listing" and not job.listing_queue and job.next_listing_url:
        job.listing_queue.append(job.next_listing_url)
    _sync_listing_head(job)
    if not job.listing_queue:
        job.phase = "fee"
        job.next_listing_url = ""
        job.current_listing_url = ""
        job.touch()
        return
    page_url = job.listing_queue[0]
    page_number = _listing_page_number(page_url)
    job.current_listing_url = page_url
    job.next_listing_url = page_url
    job.current_listing_page = page_number
    if page_number > max(1, int(UCAS_JOB_MAX_PAGES)):
        _stop_listing_with_partial(
            job,
            reason="max_pages",
            warning="UCAS job reached the configured listing page cap.",
        )
        job.touch()
        return
    if len(job.unique_course_urls) >= max(1, int(UCAS_JOB_MAX_COURSES)):
        _stop_listing_with_partial(
            job,
            reason="max_courses",
            warning="UCAS job reached the configured course cap.",
        )
        job.touch()
        return

    stat = {
        "pageNumber": page_number,
        "pageUrl": page_url,
        "fetchAttempted": True,
        "fetchStatus": "attempted",
        "httpStatus": None,
        "finalUrl": "",
        "securityPageDetected": False,
        "securityReason": "",
        "retryCountForUrl": int(job.listing_retry_counts.get(page_url, 0) or 0),
        "retryCount": int(job.listing_retry_counts.get(page_url, 0) or 0),
        "backoffApplied": False,
        "configuredDelaySeconds": job.current_listing_delay_seconds,
        "plannedDelaySeconds": 0,
        "delayAppliedSeconds": 0,
        "cardsSeen": 0,
        "cardsParsed": 0,
        "uniqueCourseUrlsParsed": 0,
        "duplicateCourseUrls": 0,
        "discoveredCourseUrls": [],
        "discoveredListingUrls": [],
        "parserWarnings": [],
        "parserErrors": [],
    }
    stat.update(
        _listing_url_context(job.seed_url, job.normalized_seed_url, page_url)
    )
    job.listing_pages_attempted += 1
    try:
        delay_seconds = _planned_delay(job, "listing")
        stat["plannedDelaySeconds"] = delay_seconds
        stat["delayAppliedSeconds"] = delay_seconds if enable_delays else 0
        await _sleep(delay_seconds, enable_delays=enable_delays)
        document = await fetch_ucas_document(
            client,
            page_url,
            retries=0,
            referer=job.last_listing_url or "https://www.ucas.com/",
            phase_delay_ms=0,
            enable_delays=False,
        )
    except Exception as exc:
        stat["fetchStatus"] = "rate_limited" if _is_rate_limit_error(exc) else "failed"
        stat["httpStatus"] = getattr(exc, "status_code", None)
        stat["finalUrl"] = str(getattr(exc, "final_url", "") or "")
        stat["securityPageDetected"] = bool(
            getattr(exc, "security_detected", False)
        )
        stat["securityReason"] = str(
            getattr(exc, "security_reason", "") or ""
        )
        stat["backoffApplied"] = bool(_is_rate_limit_error(exc))
        stat["error"] = str(exc)[:300]
        job.listing_page_stats.append(stat)
        if _is_rate_limit_error(exc):
            _set_waiting_for_rate_limit(
                job,
                phase="listing",
                url=page_url,
                exc=exc,
                retry_counts=job.listing_retry_counts,
            )
            return
        message = f"UCAS listing fetch failed: {str(exc)[:300]}"
        job.errors.append(message)
        _stop_listing_with_partial(
            job,
            reason="listing_fetch_failed",
            warning=message,
        )
        job.touch()
        return

    job.listing_retry_counts.pop(page_url, None)
    _record_successful_request(job, "listing")
    job.last_listing_url = document.final_url or page_url
    parsed = parse_ucas_listing_page(document.html, page_url, page_number)
    parsed_course_urls = [
        normalize_ucas_course_url(row.program_url, page_url)
        for row in parsed.rows
        if row.program_url
    ]
    duplicate_rows_on_page = sum(
        1 for url in parsed_course_urls if url in job.unique_course_urls
    )
    stat.update(
        {
            "fetchStatus": "fetched",
            "httpStatus": document.status_code,
            "finalUrl": document.final_url,
            "cardsSeen": parsed.cards_seen,
            "cardsParsed": len(parsed.rows),
            "uniqueCourseUrlsParsed": len(set(parsed_course_urls)),
            "duplicateCourseUrls": duplicate_rows_on_page,
            "discoveredCourseUrls": sorted(set(parsed_course_urls)),
            "parserWarnings": list(parsed.parser_warnings),
            "parserErrors": list(parsed.parser_errors),
            "expectedResultCount": parsed.expected_result_count,
            "lastPage": parsed.last_page,
            "nextPageNumber": parsed.next_page_number,
            "paginationPageNumbers": list(parsed.pagination_page_numbers),
            "paginationSignalSource": parsed.pagination_signal_source,
        }
    )
    job.listing_page_stats.append(stat)
    job.listing_pages_fetched += 1
    job.listing_pages_completed = job.listing_pages_fetched
    job.current_listing_page = page_number
    if parsed.expected_result_count is not None:
        job.expected_result_count = parsed.expected_result_count
    if parsed.last_page is not None:
        job.expected_total_pages = parsed.last_page
    elif job.expected_result_count and parsed.cards_seen:
        job.expected_total_pages = math.ceil(
            job.expected_result_count / parsed.cards_seen
        )
    if page_number == 1:
        page_two_url = build_ucas_page_url(job.normalized_seed_url, 2)
        job.diagnostics["generatedPage2Url"] = page_two_url
        job.diagnostics["page2FiltersPreserved"] = _filters_preserved(
            job.seed_url,
            page_two_url,
        )
        job.diagnostics["page2ProviderFilterPreserved"] = (
            _provider_filter_preserved(job.seed_url, page_two_url)
        )
        job.diagnostics["coursesBetaUsed"] = (
            "/explore/search/courses-beta"
            in (urlparse(job.normalized_seed_url).path or "")
        )

    new_rows = 0
    for row in parsed.rows:
        normalized = normalize_ucas_course_url(row.program_url, page_url)
        if not normalized or normalized in job.unique_course_urls:
            continue
        row.program_url = normalized
        row.detail_url = normalized
        row.fee_fetch_status = "queued"
        row.fee = UcasFeeData(
            fee_status="fee_rate_limited_pending",
            fee_notes="UCAS fee detail fetch queued for background job.",
        )
        job.course_rows.append(row)
        job.unique_course_urls.add(normalized)
        job.fee_queue.append(normalized)
        new_rows += 1
        if len(job.unique_course_urls) >= max(1, int(UCAS_JOB_MAX_COURSES)):
            break

    _mark_listing_complete(job, page_url)

    discovered_listing_urls: list[str] = []
    candidate_pages: set[int] = set(parsed.pagination_page_numbers)
    if parsed.next_page_number is not None:
        candidate_pages.add(parsed.next_page_number)
    if job.expected_total_pages is not None:
        candidate_pages.update(range(1, int(job.expected_total_pages) + 1))
    elif not candidate_pages and parsed.cards_seen >= 24:
        candidate_pages.add(page_number + 1)
    page_cap = max(1, int(UCAS_JOB_MAX_PAGES))
    for candidate_page in sorted(candidate_pages):
        if candidate_page <= page_number or candidate_page > page_cap:
            continue
        before = list(job.listing_queue)
        if _enqueue_listing_page(job, candidate_page):
            discovered_listing_urls.append(
                build_ucas_page_url(job.normalized_seed_url, candidate_page)
            )
        else:
            job.listing_queue = before
    stat["discoveredListingUrls"] = discovered_listing_urls
    job.diagnostics["lastDiscoveredListingUrls"] = discovered_listing_urls

    if not parsed.rows:
        job.warnings.append("UCAS listing page produced no course rows.")
        if (parsed.expected_result_count or job.expected_result_count) != 0:
            _stop_listing_with_partial(job, reason="no_course_rows")
        else:
            job.phase = "fee"
    elif (
        job.expected_result_count is not None
        and len(job.unique_course_urls) >= job.expected_result_count
    ):
        job.phase = "fee"
        job.listing_queue.clear()
    elif parsed.last_page is not None and page_number >= parsed.last_page:
        job.phase = "fee"
        job.listing_queue.clear()
    elif len(job.unique_course_urls) >= max(1, int(UCAS_JOB_MAX_COURSES)):
        _stop_listing_with_partial(job, reason="max_courses")
    elif (
        job.expected_total_pages is not None
        and page_number >= page_cap
        and len(job.unique_course_urls) < (job.expected_result_count or 10**12)
    ):
        _stop_listing_with_partial(
            job,
            reason="max_pages",
            warning="UCAS job reached the configured listing page cap.",
        )
    elif not job.listing_queue:
        job.phase = "fee"
    else:
        job.phase = "listing"
    if job.phase == "fee":
        job.listing_queue.clear()
        job.next_listing_url = ""
        job.current_listing_url = ""
    else:
        _sync_listing_head(job)
    job.diagnostics["lastListingRowsAdded"] = new_rows
    job.diagnostics["listingQueueLength"] = len(job.listing_queue)
    job.diagnostics["feeQueueLength"] = len(job.fee_queue)
    job.touch()


async def _fetch_fee_step(
    job: UcasJob,
    client: httpx.AsyncClient,
    *,
    enable_delays: bool,
) -> None:
    if not job._between_phase_delay_done:
        await _sleep(
            UCAS_JOB_BETWEEN_PHASE_DELAY_SECONDS,
            enable_delays=enable_delays,
        )
        job._between_phase_delay_done = True
    if not job.fee_queue:
        job.current_fee_url = ""
        job.phase = "validation"
        job.touch()
        return

    url = job.fee_queue[0]
    job.current_fee_url = url
    row = job.row_for_url(url)
    if row is None:
        job.fee_queue.pop(0)
        job.fee_skipped_count += 1
        job.touch()
        return
    if url in job.fee_cache:
        row.fee = job.fee_cache[url]
        row.fee_fetch_status = "cached"
        job.fee_queue.pop(0)
        job.completed_fee_urls.add(url)
        if row.fee.fee_status in UCAS_JOB_FINAL_FEE_STATUSES:
            job.fee_completed_count += 1
        else:
            job.fee_failed_count += 1
        job.diagnostics["lastFeeCacheHit"] = url
        job.touch()
        return
    stat = {
        "programmeName": row.program_name,
        "detailUrl": url,
        "fetchStatus": "attempted",
        "httpStatus": None,
        "finalUrl": "",
        "securityPageDetected": False,
        "retryCountForUrl": int(job.fee_retry_counts.get(url, 0) or 0),
        "retryCount": int(job.fee_retry_counts.get(url, 0) or 0),
        "backoffApplied": False,
        "configuredDelaySeconds": job.current_fee_delay_seconds,
        "plannedDelaySeconds": 0,
        "delayAppliedSeconds": 0,
        "feeSectionFound": False,
        "feeStatus": row.fee.fee_status,
        "parserWarnings": [],
        "parserErrors": [],
    }
    try:
        job.fee_attempted_count += 1
        delay_seconds = _planned_delay(job, "fee")
        stat["plannedDelaySeconds"] = delay_seconds
        stat["delayAppliedSeconds"] = delay_seconds if enable_delays else 0
        await _sleep(delay_seconds, enable_delays=enable_delays)
        document = await fetch_ucas_document(
            client,
            url,
            retries=0,
            referer=row.source_listing_url or job.last_listing_url or job.normalized_seed_url,
            phase_delay_ms=0,
            enable_delays=False,
        )
    except Exception as exc:
        stat["fetchStatus"] = "rate_limited" if _is_rate_limit_error(exc) else "failed"
        stat["httpStatus"] = getattr(exc, "status_code", None)
        stat["securityPageDetected"] = bool(
            getattr(exc, "security_detected", False)
        )
        stat["backoffApplied"] = bool(_is_rate_limit_error(exc))
        stat["error"] = str(exc)[:300]
        job.fee_page_stats.append(stat)
        if _is_rate_limit_error(exc):
            row.fee_fetch_status = "rate_limited_pending"
            row.fee = UcasFeeData(
                fee_status="fee_rate_limited_pending",
                fee_notes="UCAS fee detail fetch is waiting for rate-limit retry.",
            )
            _set_waiting_for_rate_limit(
                job,
                phase="fee",
                url=url,
                exc=exc,
                retry_counts=job.fee_retry_counts,
            )
            return
        row.fee_fetch_status = "failed"
        row.fee = UcasFeeData(
            fee_status="fee_fetch_failed",
            fee_notes=str(exc)[:300],
        )
        job.fee_failed_count += 1
        job.fee_queue.pop(0)
        job.touch()
        return

    job.fee_retry_counts.pop(url, None)
    job.fee_queue.pop(0)
    job.completed_fee_urls.add(url)
    _record_successful_request(job, "fee")
    row.fee_fetch_status = "fetched"
    try:
        if not row.source_listing_url and not row.program_name:
            detail_row = parse_ucas_detail_page(document.html, document.final_url or url)
            detail_row.fee = row.fee
            detail_row.fee_fetch_status = row.fee_fetch_status
            row.program_name = detail_row.program_name
            row.university_name = detail_row.university_name
            row.qualification = detail_row.qualification
            row.duration = detail_row.duration
            row.study_mode = detail_row.study_mode
            row.start_date_or_month = detail_row.start_date_or_month
            row.location = detail_row.location
            row.awarded_by = detail_row.awarded_by
            row.ucas_tariff_raw = detail_row.ucas_tariff_raw
            row.ucas_tariff_min = detail_row.ucas_tariff_min
            row.ucas_tariff_max = detail_row.ucas_tariff_max
            row.ucas_tariff_source = detail_row.ucas_tariff_source
        row.fee = parse_ucas_fee_page(document.html)
    except Exception as exc:
        row.fee_fetch_status = "failed"
        row.fee = UcasFeeData(
            fee_status="fee_parse_failed",
            fee_notes=str(exc)[:300],
            parser_warnings=[
                f"Unexpected UCAS fee parser failure: {str(exc)[:300]}"
            ],
        )
    if row.fee.fee_status in UCAS_JOB_FINAL_FEE_STATUSES:
        job.fee_completed_count += 1
    else:
        job.fee_failed_count += 1
    job.fee_cache[url] = row.fee
    stat.update(
        {
            "fetchStatus": "fetched",
            "httpStatus": document.status_code,
            "finalUrl": document.final_url,
            "feeStatus": row.fee.fee_status,
            "feeSectionFound": row.fee.fee_status != "fee_parse_failed",
            "parserWarnings": list(row.fee.parser_warnings),
        }
    )
    if row.fee.fee_status == "fee_parse_failed":
        stat["parserErrors"].append(row.fee.fee_notes)
    job.fee_page_stats.append(stat)
    job.touch()


def _finalize_job(job: UcasJob) -> None:
    job.phase = "complete"
    seed_type = ucas_seed_type(job.seed_url)
    page_reconciled = True
    if seed_type == "listing" and job.expected_total_pages is not None:
        page_reconciled = job.listing_pages_completed >= int(
            job.expected_total_pages
        )
    expected_reconciled = (
        not bool(job.diagnostics.get("listingIncomplete"))
        and page_reconciled
        and (
            job.expected_result_count is None
            or len(job.unique_course_urls) == job.expected_result_count
        )
    )
    all_fees_terminal = all(
        row.fee.fee_status in UCAS_JOB_FINAL_FEE_STATUSES
        for row in job.course_rows
    )
    direct_detail_valid = True
    if seed_type == "detail":
        missing = []
        if not job.course_rows or not job.course_rows[0].program_name:
            missing.append("program_name")
        if not job.course_rows or not job.course_rows[0].program_url:
            missing.append("program_url")
        if not job.course_rows or not job.course_rows[0].fee.fee_status:
            missing.append("fee_status")
        direct_detail_valid = not missing
        if missing:
            job.diagnostics["directDetailMissingRequiredFields"] = missing
            job.warnings.append(
                "UCAS direct detail parsing missed required field(s): "
                + ", ".join(missing)
                + "."
            )
    if expected_reconciled and all_fees_terminal and direct_detail_valid:
        job.status = "complete"
    else:
        job.status = "partial"
        if not expected_reconciled:
            job.warnings.append(
                "UCAS job did not reconcile the expected course count."
            )
        if not all_fees_terminal:
            job.warnings.append(
                "UCAS job has rows without terminal fee data."
            )
    job.completed_at = _now()
    job.touch()
    _delete_ucas_job_checkpoint(job.job_id)


async def run_ucas_job(
    job: UcasJob | str,
    *,
    client: Optional[httpx.AsyncClient] = None,
    auto_wait: bool = False,
    enable_delays: bool = True,
    max_steps: Optional[int] = None,
) -> UcasJob:
    if isinstance(job, str):
        found = get_ucas_job(job)
        if found is None:
            raise KeyError(f"Unknown UCAS job id: {job}")
        job = found
    if job.cancel_requested or job.status == "cancelled":
        job.status = "cancelled"
        job.touch()
        _delete_ucas_job_checkpoint(job.job_id)
        return job
    owns_client = client is None
    if client is None:
        timeout = httpx.Timeout(
            UCAS_REQUEST_TIMEOUT,
            connect=min(UCAS_REQUEST_TIMEOUT, 10.0),
        )
        client = httpx.AsyncClient(timeout=timeout, follow_redirects=True)

    steps = 0
    try:
        if job.started_at is None:
            job.started_at = _now()
        while True:
            if max_steps is not None and steps >= max_steps:
                return job
            steps += 1
            if job.cancel_requested:
                job.status = "cancelled"
                job.completed_at = _now()
                job.touch()
                _delete_ucas_job_checkpoint(job.job_id)
                return job
            if job.status in UCAS_JOB_TERMINAL_STATUSES:
                return job
            if job.status in {"waiting", "rate_limited"}:
                if job.next_retry_at and _now() < job.next_retry_at:
                    if not auto_wait:
                        return job
                    await _sleep(
                        max(0.0, (job.next_retry_at - _now()).total_seconds()),
                        enable_delays=enable_delays,
                    )
                job.status = "running"
                job.next_retry_at = None
                job.diagnostics["waiting"] = False
            else:
                job.status = "running"
            job.touch()

            if job.phase == "listing":
                await _fetch_listing_step(
                    job,
                    client,
                    enable_delays=enable_delays,
                )
            elif job.phase == "fee":
                await _fetch_fee_step(
                    job,
                    client,
                    enable_delays=enable_delays,
                )
            elif job.phase == "validation":
                _finalize_job(job)
            elif job.phase == "complete":
                return job
            else:
                job.status = "failed"
                job.errors.append(f"Unknown UCAS job phase: {job.phase}")
                job.completed_at = _now()
                job.touch()
                return job

            if job.status in {"waiting", "rate_limited"}:
                if not auto_wait:
                    return job
                if job.next_retry_at:
                    continue
                return job
            if not auto_wait and max_steps is None:
                return job
    finally:
        if owns_client:
            await client.aclose()
