import asyncio
import unittest

try:
    import main
except ModuleNotFoundError:
    from test_depth_one import _install_import_stubs

    _install_import_stubs()
    import main
from processing.page_type import classify_universal_page_type
from processing.universal_jobs import (
    UniversalRequestPacer,
    create_universal_job,
    normalize_universal_url,
)
from schemas import (
    CrawlDiagnostics,
    CrawlNextSourceCandidate,
    CrawlProgrammeCandidate,
    CrawlSupportSourceCandidate,
    ExtractedProgram,
)


def programme_candidate(name, url, source_url="https://example.edu/courses"):
    return CrawlProgrammeCandidate(
        name=name,
        url=url,
        resolvedUrl=url,
        source="anchor",
        sourceUrl=source_url,
        confidence=95,
        candidateKind="programme_detail",
        routeKind="course_detail",
        urlKind="direct",
    )


class UniversalPageClassifierTests(unittest.TestCase):
    def test_listing_like_university_page_is_programme_listing(self):
        result = classify_universal_page_type(
            "https://example.edu/courses?level=undergraduate",
            title="Find a course",
            nearby_text="Search all undergraduate courses",
        )

        self.assertEqual(result.page_type, "programme_listing")
        self.assertGreaterEqual(result.confidence, 70)

    def test_direct_programme_page_is_programme_detail(self):
        result = classify_universal_page_type(
            "https://example.edu/courses/computer-science-bsc-hons",
            h1="Computer Science BSc (Hons)",
        )

        self.assertEqual(result.page_type, "programme_detail")
        self.assertIn("programme", result.reason)

    def test_fee_page_is_fee_or_funding(self):
        result = classify_universal_page_type(
            "https://example.edu/study/fees-and-funding",
            title="Tuition fees and funding",
        )

        self.assertEqual(result.page_type, "fee_or_funding")

    def test_noise_pages_classify_safely(self):
        cases = {
            "https://example.edu/news/course-awards": "news",
            "https://example.edu/events/open-day": "event",
            "https://example.edu/privacy": "legal",
            "https://example.edu/media/course-banner.jpg": "media",
        }

        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(
                    classify_universal_page_type(url).page_type,
                    expected,
                )

    def test_unknown_page_does_not_crash_or_overclassify(self):
        result = classify_universal_page_type(
            "https://example.edu/quiet-page",
            title="Welcome",
        )

        self.assertEqual(result.page_type, "unknown")


class UniversalQueueAndStateTests(unittest.TestCase):
    def test_listing_candidates_populate_detail_pagination_and_enrichment_queues(self):
        job = create_universal_job("https://example.edu/courses")
        candidates = [
            programme_candidate(
                "Computer Science BSc",
                "https://example.edu/courses/computer-science-bsc",
            )
        ]
        next_sources = [
            CrawlNextSourceCandidate(
                url="https://example.edu/courses?page=2",
                text="Next page",
                sourceKind="pagination",
                sourceUrl="https://example.edu/courses",
            )
        ]
        support_sources = [
            CrawlSupportSourceCandidate(
                url="https://example.edu/fees",
                text="Fees",
                supportKind="fees",
                sourceUrl="https://example.edu/courses",
            )
        ]

        main.populate_universal_job_queues(
            job,
            seed_url="https://example.edu/courses",
            seed_classification={
                "pageType": "programme_listing",
                "reason": "listing test",
            },
            candidates=candidates,
            next_sources=next_sources,
            support_sources=support_sources,
        )

        self.assertGreaterEqual(len(job.listing_queue), 1)
        self.assertEqual(len(job.detail_queue), 1)
        self.assertEqual(len(job.pagination_queue), 1)
        self.assertEqual(len(job.enrichment_queue), 1)

    def test_url_dedupe_preserves_meaningful_course_query_params(self):
        first = normalize_universal_url(
            "https://example.edu/course?id=1&utm_source=x"
        )
        second = normalize_universal_url("https://example.edu/course?id=2")
        tracked_duplicate = normalize_universal_url(
            "https://example.edu/course?id=1&utm_campaign=y"
        )

        self.assertNotEqual(first, second)
        self.assertEqual(first, tracked_duplicate)


class UniversalDirectDetailAndCompletenessTests(unittest.TestCase):
    def test_direct_detail_seed_builds_one_ready_candidate(self):
        candidates, added = main.ensure_direct_detail_seed_candidate(
            [],
            seed_url="https://example.edu/courses/computer-science-bsc",
            page_title="Computer Science BSc (Hons)",
            page_type_reason="specific programme URL with title",
            page_type_confidence=92,
        )

        self.assertTrue(added)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].candidateKind, "programme_detail")
        self.assertIn("direct_detail_seed", candidates[0].qualityFlags)
        self.assertTrue(main.is_depth_one_eligible(candidates[0]).eligible)

    def test_completeness_complete_only_when_expected_count_known(self):
        diagnostics = CrawlDiagnostics(seedPageType="programme_listing")
        diagnostics.detailPagesPlanned = 1
        diagnostics.detailPagesAttempted = 1
        diagnostics.detailPagesSucceeded = 1
        row = ExtractedProgram(
            name="Computer Science BSc",
            url="https://example.edu/courses/computer-science-bsc",
            level="Bachelor's",
        )

        main.update_universal_completeness(
            diagnostics,
            rows=[row],
            extraction_mode="audit",
            expected_rows=1,
        )

        self.assertTrue(diagnostics.universalComplete)
        self.assertEqual(diagnostics.completionStatus, "complete")

    def test_unknown_expected_count_does_not_overclaim_complete(self):
        diagnostics = CrawlDiagnostics(seedPageType="programme_listing")
        row = ExtractedProgram(
            name="Computer Science BSc",
            url="https://example.edu/courses/computer-science-bsc",
            level="Bachelor's",
        )

        main.update_universal_completeness(
            diagnostics,
            rows=[row],
            extraction_mode="audit",
            expected_rows=None,
        )

        self.assertFalse(diagnostics.universalComplete)
        self.assertEqual(diagnostics.completionStatus, "unknown")

    def test_failed_or_capped_detail_marks_partial(self):
        row = ExtractedProgram(
            name="Computer Science BSc",
            url="https://example.edu/courses/computer-science-bsc",
            level="Bachelor's",
        )
        failed = CrawlDiagnostics(seedPageType="programme_listing")
        failed.detailPagesPlanned = 2
        failed.detailPagesAttempted = 2
        failed.detailPagesFailed = 1

        main.update_universal_completeness(
            failed,
            rows=[row],
            extraction_mode="audit",
            expected_rows=2,
        )

        capped = CrawlDiagnostics(seedPageType="programme_listing")
        capped.detailRunMode = "capped"
        capped.detailCapApplied = 1
        capped.eligibleDetailCandidateCount = 2

        main.update_universal_completeness(
            capped,
            rows=[row],
            extraction_mode="audit",
            expected_rows=2,
        )

        self.assertEqual(failed.completionStatus, "partial")
        self.assertEqual(capped.completionStatus, "partial")


class UniversalProvenanceAndPacingTests(unittest.TestCase):
    def test_final_rows_keep_distinct_urls_and_provenance(self):
        candidates = [
            programme_candidate(
                "Business Management BA",
                "https://example.edu/courses/business-management-ba",
            ),
            programme_candidate(
                "Business Management BA with Marketing",
                "https://example.edu/courses/business-management-marketing-ba",
            ),
        ]
        rows = [
            ExtractedProgram(
                name=candidate.name,
                url=candidate.url,
                level="Bachelor's",
            )
            for candidate in candidates
        ]

        summary = main.apply_universal_row_provenance(
            rows,
            extraction_mode="audit",
            seed_url="https://example.edu/courses",
            candidates=candidates,
            detail_diagnostics=[],
            direct_detail_mode=False,
            page_type_source="programme_listing",
        )

        self.assertEqual(len({row.detail_url for row in rows}), 2)
        self.assertEqual(rows[0].source_url, "https://example.edu/courses")
        self.assertEqual(summary["rowsWithDetailUrl"], 2)

    def test_request_pacer_records_delay_and_retry_diagnostics(self):
        async def run():
            pacer = UniversalRequestPacer(
                enabled=True,
                base_delay_ms=50,
                max_delay_ms=100,
                jitter_ratio=0,
            )
            first = await pacer.wait(
                "https://example.edu/courses/a",
                phase="detail",
                sleep=False,
            )
            second = await pacer.wait(
                "https://example.edu/courses/b",
                phase="detail",
                sleep=False,
            )
            retry = await pacer.wait(
                "https://example.edu/courses/b",
                phase="detail_retry",
                retry=True,
                sleep=False,
            )
            return first, second, retry, pacer.diagnostics()

        first, second, retry, diagnostics = asyncio.run(run())

        self.assertEqual(first, 0)
        self.assertGreaterEqual(second, 1)
        self.assertGreaterEqual(retry, 1)
        self.assertEqual(diagnostics["requestCount"], 3)
        self.assertEqual(diagnostics["retryCount"], 1)

    def test_ucas_detection_remains_first_class_and_non_ucas_is_generic(self):
        self.assertTrue(
            main.is_ucas_url("https://www.ucas.com/explore/search/courses")
        )
        self.assertFalse(main.is_ucas_url("https://example.edu/courses"))
        self.assertEqual(
            classify_universal_page_type(
                "https://example.edu/courses"
            ).page_type,
            "programme_listing",
        )


if __name__ == "__main__":
    unittest.main()
