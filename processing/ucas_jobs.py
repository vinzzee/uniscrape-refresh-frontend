"""
Slow, resumable UCAS background job runner.

This module is intentionally UCAS-specific. It reuses the deterministic UCAS
static parser/fetch helpers, but keeps state between requests so a provider
scrape can pause on UCAS rate limits instead of hammering the site inside one
normal /crawl request.
"""

from __future__ import annotations

import asyncio
import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

from config import (
    UCAS_JOB_BACKOFF_SECONDS,
    UCAS_JOB_BETWEEN_PHASE_DELAY_SECONDS,
    UCAS_JOB_DETAIL_CONCURRENCY,
    UCAS_JOB_FEE_DELAY_SECONDS,
    UCAS_JOB_LISTING_DELAY_SECONDS,
    UCAS_JOB_MAX_COURSES,
    UCAS_JOB_MAX_PAGES,
    UCAS_JOB_MAX_RETRIES_PER_URL,
    UCAS_REQUEST_TIMEOUT,
)
from processing.ucas import (
    UcasCourseRecord,
    UcasFeeData,
    build_ucas_page_url,
    fetch_ucas_document,
    is_ucas_url,
    normalize_ucas_course_url,
    normalize_ucas_listing_seed_url,
    parse_ucas_fee_page,
    parse_ucas_listing_page,
    ucas_seed_type,
)


UCAS_JOB_FINAL_FEE_STATUSES = {
    "international_fee_found",
    "same_across_listed_regions",
    "home_fee_fallback",
    "no_fee_provided",
    "option_required",
    "fee_tbc",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def _backoff_seconds(attempt_number: int) -> float:
    values = list(UCAS_JOB_BACKOFF_SECONDS or [60, 180, 300])
    index = min(max(0, attempt_number - 1), len(values) - 1)
    return max(0.0, float(values[index]))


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
    current_listing_page: int = 1
    next_listing_url: str = ""
    course_rows: list[UcasCourseRecord] = field(default_factory=list)
    unique_course_urls: set[str] = field(default_factory=set)
    fee_queue: list[str] = field(default_factory=list)
    fee_attempted_count: int = 0
    fee_completed_count: int = 0
    fee_failed_count: int = 0
    fee_skipped_count: int = 0
    rate_limited_count: int = 0
    last_rate_limit_url: str = ""
    last_rate_limit_status: Optional[int] = None
    next_retry_at: Optional[datetime] = None
    listing_retry_counts: dict[str, int] = field(default_factory=dict)
    fee_retry_counts: dict[str, int] = field(default_factory=dict)
    listing_page_stats: list[dict] = field(default_factory=list)
    fee_page_stats: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    diagnostics: dict = field(default_factory=dict)
    cancel_requested: bool = False
    last_listing_url: str = ""
    _between_phase_delay_done: bool = False

    def touch(self) -> None:
        self.updated_at = _now()

    def row_for_url(self, url: str) -> Optional[UcasCourseRecord]:
        normalized = normalize_ucas_course_url(url)
        for row in self.course_rows:
            if normalize_ucas_course_url(row.program_url) == normalized:
                return row
        return None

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
            "current_listing_page": self.current_listing_page,
            "next_listing_url": self.next_listing_url,
            "rows_collected": len(self.course_rows),
            "unique_course_urls": len(self.unique_course_urls),
            "fee_queue_size": len(self.fee_queue),
            "fee_attempted_count": self.fee_attempted_count,
            "fee_completed_count": self.fee_completed_count,
            "fee_failed_count": self.fee_failed_count,
            "fee_skipped_count": self.fee_skipped_count,
            "rate_limited_count": self.rate_limited_count,
            "last_rate_limit_url": self.last_rate_limit_url,
            "last_rate_limit_status": self.last_rate_limit_status,
            "next_retry_at": _iso(self.next_retry_at),
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "diagnostics": self.build_diagnostics(),
        }

    def build_diagnostics(self) -> dict:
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
            "status": self.status,
            "phase": self.phase,
            "expectedResultCount": self.expected_result_count,
            "expectedTotalPages": self.expected_total_pages,
            "rowsOutput": len(self.course_rows),
            "uniqueCourses": len(self.unique_course_urls),
            "listingPagesAttempted": self.listing_pages_attempted,
            "listingPagesFetched": self.listing_pages_fetched,
            "currentListingPage": self.current_listing_page,
            "nextListingUrl": self.next_listing_url,
            "feeQueueSize": len(self.fee_queue),
            "feeDetailsAttempted": self.fee_attempted_count,
            "feeDetailsFetched": fee_details_fetched,
            "feeDetailsCompleted": self.fee_completed_count,
            "feeDetailsFailed": self.fee_failed_count,
            "feeDetailsSkipped": self.fee_skipped_count,
            "feeDetailsRemaining": len(self.fee_queue),
            "configuredDetailConcurrency": int(UCAS_JOB_DETAIL_CONCURRENCY),
            "feeFetchFailedCount": self.fee_failed_count,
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
            "nextRetryAt": _iso(self.next_retry_at),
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


def reset_ucas_jobs_for_tests() -> None:
    for task in list(_tasks.values()):
        task.cancel()
    _tasks.clear()
    _jobs.clear()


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
        next_listing_url=normalized if seed_type == "listing" else "",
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
    return job


def get_ucas_job(job_id: str) -> Optional[UcasJob]:
    return _jobs.get(str(job_id))


def cancel_ucas_job(job_id: str) -> Optional[UcasJob]:
    job = get_ucas_job(job_id)
    if not job:
        return None
    job.cancel_requested = True
    job.status = "cancelled"
    job.completed_at = _now()
    job.touch()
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
    job.rate_limited_count += 1
    job.last_rate_limit_url = url
    job.last_rate_limit_status = getattr(exc, "status_code", None)
    job.next_retry_at = _now() + timedelta(seconds=delay_seconds)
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
    job.diagnostics["rateLimitBackoffSeconds"] = delay_seconds
    job.diagnostics["rateLimitBackoffApplied"] = delay_seconds > 0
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


async def _fetch_listing_step(
    job: UcasJob,
    client: httpx.AsyncClient,
    *,
    enable_delays: bool,
) -> None:
    if not job.next_listing_url:
        job.phase = "fee"
        job.touch()
        return
    page_url = job.next_listing_url
    page_number = job.current_listing_page
    if page_number > max(1, int(UCAS_JOB_MAX_PAGES)):
        job.phase = "fee"
        job.diagnostics["listingIncomplete"] = True
        job.diagnostics["paginationStoppedReason"] = "max_pages"
        job.warnings.append("UCAS job reached the configured listing page cap.")
        job.touch()
        return
    if len(job.unique_course_urls) >= max(1, int(UCAS_JOB_MAX_COURSES)):
        job.phase = "fee"
        job.diagnostics["listingIncomplete"] = True
        job.diagnostics["paginationStoppedReason"] = "max_courses"
        job.warnings.append("UCAS job reached the configured course cap.")
        job.touch()
        return

    stat = {
        "pageNumber": page_number,
        "pageUrl": page_url,
        "fetchStatus": "attempted",
        "httpStatus": None,
        "securityPageDetected": False,
        "retryCountForUrl": int(job.listing_retry_counts.get(page_url, 0) or 0),
        "cardsParsed": 0,
        "parserWarnings": [],
        "parserErrors": [],
    }
    job.listing_pages_attempted += 1
    try:
        await _sleep(UCAS_JOB_LISTING_DELAY_SECONDS, enable_delays=enable_delays)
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
        stat["securityPageDetected"] = bool(
            getattr(exc, "security_detected", False)
        )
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
        job.errors.append(f"UCAS listing fetch failed: {str(exc)[:300]}")
        job.phase = "fee"
        job.diagnostics["listingIncomplete"] = True
        job.diagnostics["paginationStoppedReason"] = "listing_fetch_failed"
        job.touch()
        return

    job.listing_retry_counts.pop(page_url, None)
    job.last_listing_url = document.final_url or page_url
    parsed = parse_ucas_listing_page(document.html, page_url, page_number)
    stat.update(
        {
            "fetchStatus": "fetched",
            "httpStatus": document.status_code,
            "finalUrl": document.final_url,
            "cardsParsed": len(parsed.rows),
            "parserWarnings": list(parsed.parser_warnings),
            "parserErrors": list(parsed.parser_errors),
            "expectedResultCount": parsed.expected_result_count,
            "lastPage": parsed.last_page,
            "nextPageNumber": parsed.next_page_number,
        }
    )
    job.listing_page_stats.append(stat)
    job.listing_pages_fetched += 1
    job.current_listing_page = page_number
    if parsed.expected_result_count is not None:
        job.expected_result_count = parsed.expected_result_count
    if parsed.last_page is not None:
        job.expected_total_pages = parsed.last_page
    elif job.expected_result_count and parsed.cards_seen:
        job.expected_total_pages = math.ceil(
            job.expected_result_count / parsed.cards_seen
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

    if not parsed.rows:
        job.warnings.append("UCAS listing page produced no course rows.")
        if (parsed.expected_result_count or job.expected_result_count) != 0:
            job.diagnostics["listingIncomplete"] = True
            job.diagnostics["paginationStoppedReason"] = "no_course_rows"
        job.phase = "fee"
    elif (
        job.expected_result_count is not None
        and len(job.unique_course_urls) >= job.expected_result_count
    ):
        job.phase = "fee"
    elif parsed.last_page is not None and page_number >= parsed.last_page:
        job.phase = "fee"
    elif len(job.unique_course_urls) >= max(1, int(UCAS_JOB_MAX_COURSES)):
        job.phase = "fee"
        job.diagnostics["listingIncomplete"] = True
        job.diagnostics["paginationStoppedReason"] = "max_courses"
    else:
        next_page = parsed.next_page_number or page_number + 1
        job.current_listing_page = next_page
        job.next_listing_url = build_ucas_page_url(
            job.normalized_seed_url,
            next_page,
        )
    if job.phase == "fee":
        job.next_listing_url = ""
    job.diagnostics["lastListingRowsAdded"] = new_rows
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
        job.phase = "validation"
        job.touch()
        return

    url = job.fee_queue[0]
    row = job.row_for_url(url)
    if row is None:
        job.fee_queue.pop(0)
        job.fee_skipped_count += 1
        job.touch()
        return
    stat = {
        "programmeName": row.program_name,
        "detailUrl": url,
        "fetchStatus": "attempted",
        "httpStatus": None,
        "securityPageDetected": False,
        "retryCountForUrl": int(job.fee_retry_counts.get(url, 0) or 0),
        "feeStatus": row.fee.fee_status,
        "parserWarnings": [],
        "parserErrors": [],
    }
    try:
        job.fee_attempted_count += 1
        await _sleep(UCAS_JOB_FEE_DELAY_SECONDS, enable_delays=enable_delays)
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
    row.fee_fetch_status = "fetched"
    try:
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
    expected_reconciled = (
        not bool(job.diagnostics.get("listingIncomplete"))
        and (
            job.expected_result_count is None
            or len(job.unique_course_urls) == job.expected_result_count
        )
    )
    all_fees_terminal = all(
        row.fee.fee_status in UCAS_JOB_FINAL_FEE_STATUSES
        for row in job.course_rows
    )
    if expected_reconciled and all_fees_terminal:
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
                return job
            if job.status in {"complete", "partial", "failed", "cancelled"}:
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

            if job.status in {"waiting", "rate_limited"} and not auto_wait:
                return job
            if job.status == "rate_limited":
                return job
            if not auto_wait and max_steps is None:
                return job
    finally:
        if owns_client:
            await client.aclose()
