import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from tests.test_depth_one import _install_import_stubs

_install_import_stubs()

import main
import processing.ucas_jobs as ucas_jobs
from processing.ucas_jobs import (
    create_ucas_job,
    reset_ucas_jobs_for_tests,
    run_ucas_job,
)
from schemas import UcasJobCreateRequest
from tests.test_ucas import (
    _FakeResponse,
    _FakeUcasClient,
    fixture,
    synthetic_listing_page,
)


UCAS_SEED = (
    "https://www.ucas.com/explore/search/courses"
    "?query=synthetic-provider&refinementList%5Bproviders%5D%5B0%5D=Example"
)


class UcasBackgroundJobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        reset_ucas_jobs_for_tests()

    async def asyncTearDown(self):
        reset_ucas_jobs_for_tests()

    async def test_create_ucas_job_returns_job_id(self):
        job = create_ucas_job(UCAS_SEED)

        self.assertTrue(job.job_id)
        self.assertEqual(job.status, "queued")
        self.assertEqual(job.phase, "listing")
        self.assertTrue(job.normalized_seed_url.endswith("page=1"))
        self.assertEqual(job.listing_queue, [job.normalized_seed_url])
        self.assertEqual(job.next_listing_url, job.normalized_seed_url)
        self.assertEqual(job.fee_queue, [])
        self.assertTrue(job.status_payload()["diagnostics"]["ucasJobMode"])

    async def test_listing_step_saves_rows_and_queues_fee_urls(self):
        listing_html = synthetic_listing_page(
            total=2,
            current_page=1,
            total_pages=1,
            start_index=1,
            card_count=2,
        )
        client = _FakeUcasClient(
            lambda url: _FakeResponse(listing_html, url=url)
        )
        job = create_ucas_job(UCAS_SEED)

        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=1,
        )

        self.assertEqual(job.listing_pages_fetched, 1)
        self.assertEqual(len(job.course_rows), 2)
        self.assertEqual(job.phase, "fee")
        self.assertEqual(len(job.fee_queue), 2)
        self.assertEqual(
            job.course_rows[0].fee.fee_status,
            "fee_rate_limited_pending",
        )
        self.assertEqual(
            client.kwargs[0]["headers"]["Referer"],
            "https://www.ucas.com/",
        )
        reloaded = ucas_jobs.get_ucas_job(job.job_id)
        self.assertIsNotNone(reloaded)
        self.assertEqual(len(reloaded.course_rows), 2)
        self.assertEqual(len(reloaded.fee_queue), 2)

    async def test_listing_page_discovers_next_page_before_fee_phase(self):
        page_one = synthetic_listing_page(
            total=44,
            current_page=1,
            total_pages=2,
            start_index=1,
            card_count=24,
        )
        client = _FakeUcasClient(
            lambda url: _FakeResponse(page_one, url=url)
        )
        job = create_ucas_job(UCAS_SEED)

        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=1,
        )

        self.assertEqual(job.phase, "listing")
        self.assertEqual(len(job.listing_queue), 1)
        self.assertEqual(
            parse_qs(urlparse(job.listing_queue[0]).query)["page"],
            ["2"],
        )
        self.assertEqual(len(job.fee_queue), 24)
        self.assertEqual(job.fee_attempted_count, 0)
        diagnostics = job.status_payload()["diagnostics"]
        self.assertEqual(diagnostics["listingQueueLength"], 1)
        self.assertTrue(diagnostics["page2FiltersPreserved"])
        self.assertEqual(
            parse_qs(urlparse(diagnostics["generatedPage2Url"]).query)[
                "refinementList[providers][0]"
            ],
            ["Example"],
        )

    async def test_listing_queue_finishes_before_fee_queue_starts(self):
        pages = {
            1: synthetic_listing_page(
                total=44,
                current_page=1,
                total_pages=2,
                start_index=1,
                card_count=24,
            ),
            2: synthetic_listing_page(
                total=44,
                current_page=2,
                total_pages=2,
                start_index=25,
                card_count=20,
            ),
        }

        def handler(url):
            page = int(parse_qs(urlparse(url).query)["page"][0])
            return _FakeResponse(pages[page], url=url)

        client = _FakeUcasClient(handler)
        job = create_ucas_job(UCAS_SEED)

        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=2,
        )

        self.assertEqual(job.phase, "fee")
        self.assertEqual(job.listing_queue, [])
        self.assertEqual(job.listing_pages_fetched, 2)
        self.assertEqual(len(job.course_rows), 44)
        self.assertEqual(len(job.fee_queue), 44)
        self.assertEqual(job.fee_attempted_count, 0)
        self.assertTrue(all("/explore/search/" in call for call in client.calls))

    async def test_fee_pages_are_fetched_sequentially_with_listing_referer(self):
        listing_html = synthetic_listing_page(
            total=2,
            current_page=1,
            total_pages=1,
            start_index=1,
            card_count=2,
        )

        def handler(url):
            if "/explore/search/" in url:
                return _FakeResponse(listing_html, url=url)
            return _FakeResponse(fixture("ucas_fee_none.html"), url=url)

        client = _FakeUcasClient(handler)
        job = create_ucas_job(UCAS_SEED)

        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=3,
        )

        fee_calls = [
            call for call in client.calls if "/explore/courses/" in call
        ]
        self.assertEqual(len(fee_calls), 2)
        self.assertIn("course-1", fee_calls[0])
        self.assertIn("course-2", fee_calls[1])
        self.assertEqual(job.fee_completed_count, 2)
        self.assertEqual(job.fee_attempted_count, 2)
        first_fee_headers = client.kwargs[1]["headers"]
        self.assertIn("/explore/search/courses", first_fee_headers["Referer"])
        self.assertIn("page=1", first_fee_headers["Referer"])
        self.assertEqual(job.completed_fee_urls, set(fee_calls))
        self.assertEqual(set(job.fee_cache), set(fee_calls))

    async def test_job_can_resume_from_checkpointed_fee_queue(self):
        listing_html = synthetic_listing_page(
            total=2,
            current_page=1,
            total_pages=1,
            start_index=1,
            card_count=2,
        )

        def handler(url):
            if "/explore/search/" in url:
                return _FakeResponse(listing_html, url=url)
            return _FakeResponse(fixture("ucas_fee_none.html"), url=url)

        client = _FakeUcasClient(handler)
        job = create_ucas_job(UCAS_SEED)
        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=1,
        )

        ucas_jobs._jobs.pop(job.job_id)
        reloaded = ucas_jobs.get_ucas_job(job.job_id)

        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.phase, "fee")
        self.assertEqual(len(reloaded.course_rows), 2)
        self.assertEqual(len(reloaded.fee_queue), 2)

        await run_ucas_job(
            reloaded,
            client=client,
            enable_delays=False,
            max_steps=1,
        )

        self.assertEqual(reloaded.fee_completed_count, 1)
        self.assertEqual(len(reloaded.fee_queue), 1)

    async def test_job_records_randomized_delays_and_adaptive_speedup(self):
        listing_html = synthetic_listing_page(
            total=1,
            current_page=1,
            total_pages=1,
            start_index=1,
            card_count=1,
        )

        def handler(url):
            if "/explore/search/" in url:
                return _FakeResponse(listing_html, url=url)
            return _FakeResponse(fixture("ucas_fee_none.html"), url=url)

        client = _FakeUcasClient(handler)
        job = create_ucas_job(UCAS_SEED)
        with patch.object(ucas_jobs.random, "uniform", side_effect=[3.2, 4.2]):
            with patch.object(ucas_jobs, "UCAS_SUCCESS_STREAK_TO_SPEED_UP", 2):
                await run_ucas_job(
                    job,
                    client=client,
                    enable_delays=False,
                    max_steps=2,
                )

        self.assertEqual(
            job.listing_page_stats[0]["plannedDelaySeconds"],
            3.2,
        )
        self.assertEqual(job.fee_page_stats[0]["plannedDelaySeconds"], 4.2)
        self.assertEqual(job.success_streak, 2)
        self.assertLess(job.current_fee_delay_seconds, 4)
        self.assertEqual(
            job.delay_adjustment_reason,
            "fee_success_streak_speed_up",
        )

    async def test_listing_rate_limit_respects_retry_after_and_retries_same_url(
        self,
    ):
        listing_html = synthetic_listing_page(
            total=1,
            current_page=1,
            total_pages=1,
            start_index=1,
            card_count=1,
        )
        responses = [
            _FakeResponse(
                "too many requests",
                status_code=429,
                url=UCAS_SEED,
                headers={"Retry-After": "42"},
            ),
            _FakeResponse(listing_html, url=UCAS_SEED),
        ]
        client = _FakeUcasClient(lambda url: responses.pop(0))
        job = create_ucas_job(UCAS_SEED)

        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=1,
        )

        self.assertEqual(job.status, "waiting")
        self.assertEqual(job.phase, "listing")
        self.assertEqual(job.listing_pages_fetched, 0)
        self.assertEqual(job.diagnostics["rateLimitRetryAfter"], 42.0)
        self.assertTrue(job.diagnostics["rateLimitBackoffApplied"])
        self.assertIsNotNone(job.last_rate_limit_at)
        self.assertEqual(job.success_streak, 0)

        job.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=1,
        )

        self.assertEqual(client.calls[0], client.calls[1])
        self.assertEqual(job.listing_pages_fetched, 1)
        self.assertEqual(job.phase, "fee")

    async def test_page_two_rate_limit_waits_without_cancelling_or_restarting(self):
        page_one = synthetic_listing_page(
            total=44,
            current_page=1,
            total_pages=2,
            start_index=1,
            card_count=24,
        )
        page_two = synthetic_listing_page(
            total=44,
            current_page=2,
            total_pages=2,
            start_index=25,
            card_count=20,
        )
        page_two_should_rate_limit = True

        def handler(url):
            nonlocal page_two_should_rate_limit
            page = int(parse_qs(urlparse(url).query)["page"][0])
            if page == 1:
                return _FakeResponse(page_one, url=url)
            if page_two_should_rate_limit:
                return _FakeResponse(
                    "too many requests",
                    status_code=429,
                    url=url,
                    headers={"Retry-After": "1"},
                )
            return _FakeResponse(page_two, url=url)

        client = _FakeUcasClient(handler)
        job = create_ucas_job(UCAS_SEED)

        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=1,
        )
        page_two_url = job.listing_queue[0]

        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=1,
        )

        self.assertIn(job.status, {"waiting", "rate_limited"})
        self.assertNotEqual(job.status, "cancelled")
        self.assertEqual(job.phase, "listing")
        self.assertEqual(job.current_listing_page, 2)
        self.assertEqual(job.listing_queue[0], page_two_url)
        self.assertEqual(len(job.course_rows), 24)
        self.assertEqual(job.fee_attempted_count, 0)
        diagnostics = job.status_payload()["diagnostics"]
        self.assertTrue(diagnostics["waiting"])
        self.assertTrue(diagnostics["ucasRateLimited"])
        self.assertTrue(diagnostics["paginationBlocked"])
        self.assertEqual(diagnostics["currentListingUrl"], page_two_url)
        self.assertEqual(
            diagnostics["paginationStoppedReason"],
            "rate_limited_waiting_for_retry",
        )

        page_two_should_rate_limit = False
        job.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=1,
        )

        listing_calls = [
            call for call in client.calls if "/explore/search/" in call
        ]
        self.assertEqual(
            listing_calls,
            [job.normalized_seed_url, page_two_url, page_two_url],
        )
        self.assertEqual(job.listing_pages_fetched, 2)
        self.assertEqual(job.phase, "fee")
        self.assertEqual(len(job.course_rows), 44)

    async def test_repeated_fee_rate_limit_marks_remaining_rows_partial(self):
        listing_html = synthetic_listing_page(
            total=2,
            current_page=1,
            total_pages=1,
            start_index=1,
            card_count=2,
        )

        def handler(url):
            if "/explore/search/" in url:
                return _FakeResponse(listing_html, url=url)
            return _FakeResponse(
                "security/rate limit",
                status_code=429,
                url=url,
                headers={"Retry-After": "1"},
            )

        client = _FakeUcasClient(handler)
        job = create_ucas_job(UCAS_SEED)
        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=1,
        )

        with patch.object(ucas_jobs, "UCAS_JOB_MAX_RETRIES_PER_URL", 2):
            await run_ucas_job(
                job,
                client=client,
                enable_delays=False,
                max_steps=1,
            )
            self.assertEqual(job.status, "waiting")
            self.assertEqual(job.fee_attempted_count, 1)
            self.assertEqual(
                job.course_rows[0].fee.fee_status,
                "fee_rate_limited_pending",
            )

            job.next_retry_at = (
                datetime.now(timezone.utc) - timedelta(seconds=1)
            )
            await run_ucas_job(
                job,
                client=client,
                enable_delays=False,
                max_steps=1,
            )

        self.assertEqual(job.status, "rate_limited")
        self.assertEqual(job.phase, "fee")
        self.assertEqual(job.fee_attempted_count, 2)
        self.assertFalse(job.is_complete())
        self.assertEqual(len(job.course_rows), 2)
        self.assertEqual(
            {
                row.fee.fee_status
                for row in job.course_rows
            },
            {"fee_not_attempted_due_to_rate_limit"},
        )
        results = job.results_payload()
        self.assertTrue(results["partial"])
        self.assertFalse(results["ucasComplete"])
        diagnostics = results["ucasDiagnostics"]
        self.assertEqual(diagnostics["feeFetchSkippedDueToRateLimitCount"], 2)
        self.assertEqual(
            diagnostics["rateLimitFirstDetectedAtPhase"],
            "fee",
        )
        self.assertIn("course-1", diagnostics["rateLimitFirstUrl"])
        self.assertEqual(
            diagnostics["feePhaseStoppedReason"],
            "rate_limited_max_retries",
        )
        self.assertGreaterEqual(job.current_fee_delay_seconds, 4)
        self.assertEqual(job.success_streak, 0)

    async def test_rate_limited_job_can_resume_same_pending_fee_url(self):
        listing_html = synthetic_listing_page(
            total=1,
            current_page=1,
            total_pages=1,
            start_index=1,
            card_count=1,
        )
        fee_should_rate_limit = True

        def handler(url):
            nonlocal fee_should_rate_limit
            if "/explore/search/" in url:
                return _FakeResponse(listing_html, url=url)
            if fee_should_rate_limit:
                return _FakeResponse(
                    "security/rate limit",
                    status_code=429,
                    url=url,
                    headers={"Retry-After": "1"},
                )
            return _FakeResponse(fixture("ucas_fee_none.html"), url=url)

        client = _FakeUcasClient(handler)
        job = create_ucas_job(UCAS_SEED)
        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=1,
        )
        with patch.object(ucas_jobs, "UCAS_JOB_MAX_RETRIES_PER_URL", 1):
            await run_ucas_job(
                job,
                client=client,
                enable_delays=False,
                max_steps=1,
            )

        self.assertEqual(job.status, "rate_limited")
        pending_url = job.fee_queue[0]
        self.assertIn("course-1", pending_url)

        fee_should_rate_limit = False
        job.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=1,
        )

        self.assertEqual(job.status, "running")
        self.assertEqual(job.fee_queue, [])
        self.assertEqual(
            job.course_rows[0].fee.fee_status,
            "no_fee_provided",
        )
        fee_calls = [
            call for call in client.calls if "/explore/courses/" in call
        ]
        self.assertEqual(fee_calls[0], fee_calls[1])

    async def test_no_row_listing_is_partial_not_silent_complete(self):
        listing_html = synthetic_listing_page(
            total=5,
            current_page=1,
            total_pages=1,
            start_index=1,
            card_count=0,
        )
        client = _FakeUcasClient(
            lambda url: _FakeResponse(listing_html, url=url)
        )
        job = create_ucas_job(UCAS_SEED)

        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=10,
        )

        self.assertEqual(job.status, "partial")
        self.assertFalse(job.is_complete())
        self.assertEqual(
            job.diagnostics["paginationStoppedReason"],
            "no_course_rows",
        )

    async def test_page_cap_partial_still_fetches_saved_fee_rows(self):
        listing_html = synthetic_listing_page(
            total=2,
            current_page=1,
            total_pages=2,
            start_index=1,
            card_count=1,
        )

        def handler(url):
            if "/explore/search/" in url:
                return _FakeResponse(listing_html, url=url)
            return _FakeResponse(fixture("ucas_fee_none.html"), url=url)

        client = _FakeUcasClient(handler)
        job = create_ucas_job(UCAS_SEED)

        with patch.object(ucas_jobs, "UCAS_JOB_MAX_PAGES", 1):
            await run_ucas_job(
                job,
                client=client,
                enable_delays=False,
                max_steps=10,
            )

        self.assertEqual(job.status, "partial")
        self.assertEqual(job.fee_completed_count, 1)
        self.assertEqual(
            job.course_rows[0].fee.fee_status,
            "no_fee_provided",
        )
        self.assertEqual(
            job.diagnostics["paginationStoppedReason"],
            "max_pages",
        )

    async def test_final_results_are_catalog_compatible_when_fees_terminal(self):
        listing_html = synthetic_listing_page(
            total=1,
            current_page=1,
            total_pages=1,
            start_index=1,
            card_count=1,
        )

        def handler(url):
            if "/explore/search/" in url:
                return _FakeResponse(listing_html, url=url)
            return _FakeResponse(fixture("ucas_fee_none.html"), url=url)

        client = _FakeUcasClient(handler)
        job = create_ucas_job(UCAS_SEED)
        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=10,
        )

        results = job.results_payload()
        self.assertEqual(job.status, "complete")
        self.assertFalse(results["partial"])
        self.assertTrue(results["ucasComplete"])
        self.assertEqual(results["catalogRowCount"], 1)
        self.assertEqual(results["programmeCount"], 1)
        self.assertEqual(results["programCount"], 1)
        self.assertTrue(results["staticOnly"])
        self.assertFalse(results["llmUsed"])
        self.assertFalse(results["playwrightUsed"])

    async def test_direct_detail_job_populates_metadata_and_fee(self):
        url = (
            "https://www.ucas.com/explore/courses/e5bba650/"
            "accountancy-and-finance-with-placement?studyYear=2026"
        )
        client = _FakeUcasClient(
            lambda request_url: _FakeResponse(
                fixture("ucas_detail_direct.html"),
                url=request_url,
            )
        )
        job = create_ucas_job(url)

        await run_ucas_job(
            job,
            client=client,
            enable_delays=False,
            max_steps=5,
        )

        self.assertEqual(job.status, "complete")
        self.assertEqual(
            job.course_rows[0].program_name,
            "Accountancy and Finance with Placement",
        )
        self.assertEqual(job.course_rows[0].ucas_tariff_min, 112)
        self.assertEqual(
            job.course_rows[0].fee.fee_status,
            "international_fee_found",
        )


class UcasJobRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        reset_ucas_jobs_for_tests()

    async def asyncTearDown(self):
        reset_ucas_jobs_for_tests()

    async def test_ucas_job_endpoints_return_status_results_and_cancel(self):
        created = await main.create_ucas_job_route(
            UcasJobCreateRequest(url=UCAS_SEED, autostart=False),
            authenticated_user={"email": "tester@example.com"},
        )

        self.assertTrue(created.job_id)
        self.assertEqual(created.status, "queued")

        status = await main.get_ucas_job_route(
            created.job_id,
            authenticated_user={"email": "tester@example.com"},
        )
        self.assertEqual(status.job_id, created.job_id)

        results = await main.get_ucas_job_results_route(
            created.job_id,
            authenticated_user={"email": "tester@example.com"},
        )
        self.assertEqual(results.job_id, created.job_id)
        self.assertEqual(results.catalogRows, [])
        self.assertTrue(results.ucasMode)

        cancelled = await main.cancel_ucas_job_route(
            created.job_id,
            authenticated_user={"email": "tester@example.com"},
        )
        self.assertEqual(cancelled.status, "cancelled")


if __name__ == "__main__":
    unittest.main()
