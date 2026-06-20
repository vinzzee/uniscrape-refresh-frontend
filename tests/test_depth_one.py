import sys
import types
import unittest


def _install_import_stubs():
    """Allow pure backend helper tests without starting FastAPI/Playwright."""
    if "fastapi" not in sys.modules:
        fastapi = types.ModuleType("fastapi")

        class DummyApp:
            def __init__(self, *args, **kwargs):
                pass

            def add_middleware(self, *args, **kwargs):
                pass

            def get(self, *args, **kwargs):
                return lambda function: function

            def post(self, *args, **kwargs):
                return lambda function: function

        class DummyHttpException(Exception):
            def __init__(self, status_code=500, detail=""):
                self.status_code = status_code
                self.detail = detail
                super().__init__(detail)

        fastapi.FastAPI = DummyApp
        fastapi.Header = lambda default="": default
        fastapi.HTTPException = DummyHttpException
        sys.modules["fastapi"] = fastapi

        middleware = types.ModuleType("fastapi.middleware")
        cors = types.ModuleType("fastapi.middleware.cors")
        cors.CORSMiddleware = object
        sys.modules["fastapi.middleware"] = middleware
        sys.modules["fastapi.middleware.cors"] = cors

    if "jwt" not in sys.modules:
        jwt = types.ModuleType("jwt")
        jwt.encode = lambda *args, **kwargs: ""
        jwt.decode = lambda *args, **kwargs: {}
        sys.modules["jwt"] = jwt

    for name in [
        "google",
        "google.auth",
        "google.auth.transport",
        "google.auth.transport.requests",
        "google.oauth2",
        "google.oauth2.id_token",
    ]:
        sys.modules.setdefault(name, types.ModuleType(name))
    sys.modules["google.auth.transport"].requests = sys.modules[
        "google.auth.transport.requests"
    ]
    sys.modules["google.oauth2"].id_token = sys.modules["google.oauth2.id_token"]
    sys.modules["google.oauth2.id_token"].verify_oauth2_token = (
        lambda *args, **kwargs: {}
    )

    if "playwright.async_api" not in sys.modules:
        playwright = types.ModuleType("playwright")
        async_api = types.ModuleType("playwright.async_api")

        class DummyPlaywrightTimeoutError(Exception):
            pass

        async_api.async_playwright = lambda: None
        async_api.TimeoutError = DummyPlaywrightTimeoutError
        sys.modules["playwright"] = playwright
        sys.modules["playwright.async_api"] = async_api


_install_import_stubs()

import main
from processing.markdown import build_detail_markdown_with_diagnostics
from schemas import (
    CatalogCourseRow,
    CrawlProgrammeCandidate,
    CrawlRequest,
    CrawlResponse,
    ExtractedProgram,
    ExtractRequest,
)


def detail_candidate(name, url, confidence=90):
    return CrawlProgrammeCandidate(
        name=name,
        url=url,
        confidence=confidence,
        candidateKind="programme_detail",
        routeKind="course_detail",
        urlKind="direct",
    )


class DepthOneFoundationTests(unittest.TestCase):
    def test_request_controls_default_disabled_and_hard_capped(self):
        extract_request = ExtractRequest(url="https://example.edu")
        crawl_request = CrawlRequest(url="https://example.edu")

        self.assertFalse(extract_request.extract_details)
        self.assertFalse(crawl_request.extract_details)
        self.assertEqual(extract_request.max_detail_pages, 10)
        self.assertEqual(crawl_request.max_detail_pages, 10)

        with self.assertRaises(Exception):
            ExtractRequest(url="https://example.edu", max_detail_pages=26)
        with self.assertRaises(Exception):
            CrawlRequest(url="https://example.edu", max_detail_pages=26)

        disabled_response = CrawlResponse(
            seedUrl="https://example.edu",
            programmes=[],
            programmeCount=0,
        ).model_dump(exclude_unset=True)
        self.assertNotIn("extractionMode", disabled_response)
        self.assertNotIn("catalogRows", disabled_response)
        self.assertNotIn("catalogRowCount", disabled_response)

    def test_selection_uses_existing_classification_and_records_skip_reasons(self):
        fixtures = [
            detail_candidate(
                "LCCA Fashion Management",
                "https://www.lcca.org.uk/courses/fashion-management/",
            ),
            detail_candidate(
                "Heriot-Watt Computer Science",
                "https://www.hw.ac.uk/study/undergraduate/computer-science",
            ),
            detail_candidate(
                "UEM Data Science",
                "https://universidadeuropea.com/en/degree-data-science-madrid/",
            ),
            detail_candidate(
                "Falmouth Illustration",
                "https://www.falmouth.ac.uk/study/undergraduate/illustration",
            ),
            CrawlProgrammeCandidate(
                name="Fees and funding",
                url="https://example.edu/study/fees",
                confidence=95,
                candidateKind="support_enrichment",
                routeKind="support_page",
            ),
        ]

        selected, tasks = main.build_detail_extraction_tasks(
            fixtures,
            max_detail_pages=2,
            extraction_mode="audit",
        )

        self.assertEqual(len(selected), 2)
        self.assertEqual(sum(task.selected for task in tasks), 2)
        self.assertTrue(
            all(task.skipReason for task in tasks if not task.selected)
        )
        self.assertTrue(
            any("cap" in task.skipReason for task in tasks if not task.selected)
        )
        self.assertTrue(
            any(
                "not a programme detail" in task.skipReason
                for task in tasks
                if task.candidateName == "Fees and funding"
            )
        )

    def test_catalog_merge_preserves_strong_listing_values(self):
        source_url = "https://example.edu/courses/computer-science"
        base = CatalogCourseRow(
            courseName="Computer Science BSc",
            courseUrl=source_url,
            levelOfStudy="Bachelors",
            location="London",
        )
        detail = CatalogCourseRow(
            courseName="BSc (Hons) Computer Science",
            courseUrl="https://weaker.example/other",
            levelOfStudy="Unknown",
            duration="3 years full-time",
            fees="GBP 18,000 per year",
            location="",
        )

        merged = main.merge_catalog_row(base, detail, source_url=source_url)

        self.assertEqual(merged.courseName, "Computer Science BSc")
        self.assertEqual(merged.courseUrl, source_url)
        self.assertEqual(merged.levelOfStudy, "Bachelors")
        self.assertEqual(merged.location, "London")
        self.assertEqual(merged.duration, "3 years full-time")
        self.assertEqual(merged.fees, "GBP 18,000 per year")

    def test_max_detail_pages_five_is_respected(self):
        candidates = [
            detail_candidate(
                f"Programme {index}",
                f"https://example.edu/courses/programme-{index}",
            )
            for index in range(7)
        ]
        selected, tasks = main.build_detail_extraction_tasks(
            candidates,
            max_detail_pages=5,
            extraction_mode="catalog",
        )

        self.assertEqual(len(selected), 5)
        self.assertEqual(sum(task.selected for task in tasks), 5)
        self.assertEqual(
            sum("cap (5)" in task.skipReason for task in tasks),
            2,
        )

    def test_detail_markdown_removes_chrome_and_preserves_rich_fields(self):
        html = """
        <html>
          <nav>Find a course News Events</nav>
          <main>
            <h1>MSc Data Science</h1>
            <h2>Key facts</h2><p>Duration: 1 year full-time</p>
            <h2>Entry requirements</h2>
            <p>IELTS 6.5. International applicants need a bachelor's degree.</p>
            <h2>Fees and funding</h2><p>International tuition: GBP 20,000.</p>
            <h2>Course structure</h2><p>180 UK credits. Machine Learning module.</p>
            <h2>How to apply</h2><p>September intake.</p>
          </main>
          <footer>Privacy Newsletter Social media</footer>
        </html>
        """
        markdown, diagnostics = build_detail_markdown_with_diagnostics(
            html,
            "https://example.edu/courses/msc-data-science",
        )

        self.assertNotIn("Find a course News Events", markdown)
        self.assertNotIn("Privacy Newsletter", markdown)
        for expected in [
            "MSc Data Science",
            "Duration",
            "IELTS",
            "International tuition",
            "180 UK credits",
            "September intake",
        ]:
            self.assertIn(expected, markdown)
        self.assertEqual(diagnostics["sourceUsed"], "rendered")
        self.assertGreater(diagnostics["markdownCharsBeforeCompaction"], 0)
        self.assertGreater(diagnostics["markdownCharsAfterCompaction"], 0)


class DepthOneFailureIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_failed_detail_task_does_not_stop_remaining_tasks(self):
        candidates = [
            detail_candidate(
                "Broken Course",
                "https://example.edu/courses/broken-course",
            ),
            detail_candidate(
                "Working Course One",
                "https://example.edu/courses/working-one",
            ),
            detail_candidate(
                "Working Course Two",
                "https://example.edu/courses/working-two",
            ),
        ]
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="audit",
            extract_details=True,
            max_detail_pages=3,
            max_model_calls_per_request=3,
            detail_delay_ms=0,
        )

        original_render = main.render_programme_detail_page_for_markdown
        original_markdown = main.build_detail_markdown_with_diagnostics
        original_extract = main.extract_single_programme_from_detail_markdown

        async def fake_render(context, url, warnings):
            if "broken-course" in url:
                raise RuntimeError("fixture render failure")
            return (
                "<main><h1>Course</h1><p>Duration: 1 year full-time.</p>"
                "<p>Entry requirements include IELTS 6.5 and a recognised degree.</p>"
                "<p>Course structure includes taught modules and a final project.</p></main>"
            ), 200, 5, []

        def fake_markdown(html, url):
            markdown = (
                "# Course\n\nDuration: 1 year full-time\n\n"
                "Entry requirements: IELTS 6.5 and a recognised bachelor's degree.\n\n"
                "Course structure: taught modules plus an independent final project."
            )
            return markdown, {
                "sourceUsed": "rendered",
                "markdownCharsBeforeCompaction": len(markdown) + 20,
                "markdownCharsAfterCompaction": len(markdown),
            }

        async def fake_extract(markdown, url, candidate, request, warnings):
            return [
                ExtractedProgram(
                    name=candidate.name,
                    url=url,
                    duration="1 year",
                    entry_ielts="6.5",
                )
            ], "fixture-model", []

        main.render_programme_detail_page_for_markdown = fake_render
        main.build_detail_markdown_with_diagnostics = fake_markdown
        main.extract_single_programme_from_detail_markdown = fake_extract
        try:
            programmes, catalog_rows, summary, tasks = (
                await main.run_capped_detail_extraction(
                    context=object(),
                    candidates=candidates,
                    request=request,
                    warnings=[],
                    runtime=None,
                )
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render
            main.build_detail_markdown_with_diagnostics = original_markdown
            main.extract_single_programme_from_detail_markdown = original_extract

        self.assertEqual(len(programmes), 2)
        self.assertEqual(catalog_rows, [])
        self.assertEqual(summary.detailPagesVisited, 3)
        self.assertEqual(summary.detailPagesSucceeded, 2)
        self.assertEqual(summary.detailPagesFailed, 1)
        self.assertEqual(
            [task.status for task in tasks].count("succeeded"),
            2,
        )
        self.assertEqual(
            [task.status for task in tasks].count("failed"),
            1,
        )
        failed = next(task for task in tasks if task.status == "failed")
        self.assertIn("fixture render failure", failed.errorMessage)

    async def test_catalog_mode_returns_one_enriched_row_per_successful_detail(self):
        candidate = detail_candidate(
            "Data Science MSc",
            "https://example.edu/courses/data-science-msc",
        )
        candidate.level = "Masters"
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="catalog",
            extract_details=True,
            max_detail_pages=1,
            max_model_calls_per_request=1,
            detail_delay_ms=0,
        )

        original_render = main.render_programme_detail_page_for_markdown
        original_markdown = main.build_detail_markdown_with_diagnostics
        original_extract = main.extract_single_catalog_row_from_detail_markdown

        async def fake_render(context, url, warnings):
            return (
                "<main><h1>Data Science MSc</h1><p>Duration: 1 year.</p>"
                "<p>Fees: GBP 20,000. Location: London. Language: English.</p>"
                "<p>Mode of study: On-campus. Credits: 180 UK credits.</p></main>"
            ), 200, 7, []

        def fake_markdown(html, url):
            markdown = (
                "# Data Science MSc\n\nDuration: 1 year full-time.\n\n"
                "Fees: GBP 20,000. Location: London. Language: English.\n\n"
                "Mode of study: On-campus. Credits: 180 UK credits."
            )
            return markdown, {
                "sourceUsed": "rendered",
                "markdownCharsBeforeCompaction": len(markdown) + 10,
                "markdownCharsAfterCompaction": len(markdown),
            }

        async def fake_extract(markdown, url, candidate):
            return [
                CatalogCourseRow(
                    courseName="MSc Data Science",
                    courseUrl="",
                    duration="1 year full-time",
                    fees="GBP 20,000",
                    location="London",
                    language="English",
                    modeOfStudy="On-campus",
                    credits="180",
                    creditsUnit="UK credits",
                )
            ], "fixture-model", []

        main.render_programme_detail_page_for_markdown = fake_render
        main.build_detail_markdown_with_diagnostics = fake_markdown
        main.extract_single_catalog_row_from_detail_markdown = fake_extract
        try:
            programmes, rows, summary, tasks = (
                await main.run_capped_detail_extraction(
                    context=object(),
                    candidates=[candidate],
                    request=request,
                    warnings=[],
                    runtime=None,
                )
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render
            main.build_detail_markdown_with_diagnostics = original_markdown
            main.extract_single_catalog_row_from_detail_markdown = original_extract

        self.assertEqual(programmes, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].courseUrl, candidate.url)
        self.assertEqual(rows[0].levelOfStudy, "Masters")
        self.assertEqual(rows[0].fees, "GBP 20,000")
        self.assertEqual(summary.detailPagesSucceeded, 1)
        self.assertEqual(tasks[0].status, "succeeded")
        self.assertEqual(tasks[0].parsedResult["courseUrl"], candidate.url)


if __name__ == "__main__":
    unittest.main()
