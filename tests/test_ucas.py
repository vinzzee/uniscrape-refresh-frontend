import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

import httpx

from tests.test_depth_one import _install_import_stubs

_install_import_stubs()

import main
from processing.ucas import (
    UcasCourseRecord,
    UcasExtractionResult,
    UcasFeeData,
    build_ucas_page_url,
    deduplicate_ucas_rows,
    extract_ucas,
    is_ucas_url,
    parse_ucas_fee_page,
    parse_ucas_listing_page,
    parse_ucas_tariff,
)
from schemas import CrawlRequest, ExtractRequest


FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


class UcasDetectionAndPaginationTests(unittest.TestCase):
    def test_supported_ucas_urls_are_detected(self):
        urls = [
            "https://www.ucas.com/explore/search/courses?query=law",
            "https://www.ucas.com/explore/search/all?query=law",
            "https://www.ucas.com/explore/courses/abc123/law",
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertTrue(is_ucas_url(url))

    def test_non_ucas_urls_are_not_detected(self):
        urls = [
            "https://example.edu/explore/search/courses",
            "https://ucas.example.com/explore/search/courses",
            "https://www.ucas.com/search",
            "https://www.ucas.com/explore/providers/example",
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertFalse(is_ucas_url(url))

    def test_pagination_builder_preserves_query_and_sets_page(self):
        url = (
            "https://www.ucas.com/explore/search/courses"
            "?query=computer+science&refinementList%5BstudyYear%5D%5B0%5D=2026"
            "&page=7"
        )
        changed = build_ucas_page_url(url, 3)
        self.assertIn("query=computer+science", changed)
        self.assertIn(
            "refinementList%5BstudyYear%5D%5B0%5D=2026",
            changed,
        )
        self.assertIn("page=3", changed)
        self.assertNotIn("page=7", changed)

    def test_deduplication_preserves_distinct_course_options(self):
        base = "https://www.ucas.com/explore/courses/course-id/example"
        rows = [
            UcasCourseRecord(program_url=f"{base}?studyYear=2026&courseOptionId=a"),
            UcasCourseRecord(program_url=f"{base}?courseOptionId=a&studyYear=2026&utm_source=test"),
            UcasCourseRecord(program_url=f"{base}?studyYear=2026&courseOptionId=b"),
        ]
        deduplicated = deduplicate_ucas_rows(rows)
        self.assertEqual(len(deduplicated), 2)
        self.assertIn("courseOptionId=a", deduplicated[0].program_url)
        self.assertIn("courseOptionId=b", deduplicated[1].program_url)


class UcasListingParserTests(unittest.TestCase):
    def test_listing_parser_extracts_multiple_rows(self):
        parsed = parse_ucas_listing_page(
            fixture("ucas_listing.html"),
            "https://www.ucas.com/explore/search/courses?query=computing&page=2",
            2,
        )
        self.assertEqual(len(parsed.rows), 2)
        self.assertEqual(parsed.rows[0].program_name, "Computer Science")
        self.assertEqual(parsed.rows[0].university_name, "Example University")
        self.assertEqual(parsed.rows[0].qualification, "BSc (Hons)")
        self.assertEqual(parsed.rows[0].duration, "3 years")
        self.assertEqual(parsed.rows[0].study_mode, "Full-time")
        self.assertEqual(parsed.rows[0].location, "Main Campus")
        self.assertEqual(parsed.rows[0].listing_page_number, 2)
        self.assertEqual(parsed.current_page, 2)
        self.assertEqual(parsed.last_page, 4)

    def test_tariff_raw_text_and_safe_numeric_range_are_preserved(self):
        parsed = parse_ucas_listing_page(
            fixture("ucas_listing.html"),
            "https://www.ucas.com/explore/search/courses?page=2",
            2,
        )
        row = parsed.rows[0]
        self.assertEqual(row.ucas_tariff_raw, "96 - 120 points")
        self.assertEqual(row.ucas_tariff_min, 96)
        self.assertEqual(row.ucas_tariff_max, 120)
        self.assertEqual(parse_ucas_tariff("96 points"), (96, 96))
        self.assertEqual(parse_ucas_tariff("112-128"), (112, 128))
        self.assertEqual(parse_ucas_tariff("N/A"), (None, None))
        self.assertEqual(parse_ucas_tariff("around 112 points"), (None, None))

    def test_ordinary_page_links_are_not_a_last_page_signal(self):
        html = """
        <article>
          <a href="/explore/courses/course-one/example" title="Example"></a>
        </article>
        <nav><a href="?query=test&page=1">1</a></nav>
        """
        parsed = parse_ucas_listing_page(
            html,
            "https://www.ucas.com/explore/search/courses?query=test&page=1",
            1,
        )
        self.assertIsNone(parsed.last_page)


class UcasFeeParserTests(unittest.TestCase):
    def test_international_fee_is_preferred(self):
        fee = parse_ucas_fee_page(fixture("ucas_fee_international.html"))
        self.assertEqual(fee.international_fee_raw, "£18,750")
        self.assertEqual(fee.international_fee_amount, 18750)
        self.assertEqual(fee.home_fee_amount, 9535)
        self.assertEqual(fee.preferred_fee_amount, 18750)
        self.assertEqual(fee.fee_status, "international_fee_found")
        self.assertEqual(fee.fee_basis, "per_year")
        self.assertEqual(len(fee.raw_fee_rows), 2)

    def test_eu_and_international_fee_is_preferred(self):
        fee = parse_ucas_fee_page(
            fixture("ucas_fee_eu_international.html")
        )
        self.assertEqual(fee.international_fee_amount, 21400)
        self.assertEqual(fee.preferred_fee_type, "EU & International")
        self.assertEqual(fee.fee_status, "international_fee_found")

    def test_identical_regional_fees_are_collapsed(self):
        fee = parse_ucas_fee_page(fixture("ucas_fee_same_regions.html"))
        self.assertEqual(fee.preferred_fee_amount, 12000)
        self.assertEqual(
            fee.preferred_fee_type,
            "same_across_listed_regions",
        )
        self.assertEqual(
            fee.fee_status,
            "same_across_listed_regions",
        )

    def test_no_fee_provided_status(self):
        fee = parse_ucas_fee_page(fixture("ucas_fee_none.html"))
        self.assertEqual(fee.fee_status, "no_fee_provided")
        self.assertIsNone(fee.preferred_fee_amount)

    def test_option_required_status(self):
        fee = parse_ucas_fee_page(
            fixture("ucas_fee_option_required.html")
        )
        self.assertEqual(fee.fee_status, "option_required")
        self.assertIsNone(fee.preferred_fee_amount)

    def test_scholarship_prose_is_not_parsed_as_tuition(self):
        fee = parse_ucas_fee_page(
            fixture("ucas_fee_scholarship_only.html")
        )
        self.assertEqual(fee.fee_status, "no_fee_found")
        self.assertEqual(fee.raw_fee_rows, [])
        self.assertIsNone(fee.preferred_fee_amount)

    def test_concrete_non_international_fee_is_marked_as_fallback(self):
        fee = parse_ucas_fee_page(
            """
            <section id="fees-and-funding">
              <h2>Fees and funding</h2>
              <table><tbody>
                <tr><td>Home</td><td>£9,535</td></tr>
              </tbody></table>
            </section>
            """
        )
        self.assertEqual(fee.fee_status, "fallback_fee")
        self.assertEqual(fee.preferred_fee_amount, 9535)
        self.assertEqual(fee.preferred_fee_type, "fallback:Home")


class _FakeResponse:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=httpx.Request("GET", "https://www.ucas.com/"),
                response=httpx.Response(self.status_code),
            )


class _FakeUcasClient:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def get(self, url):
        self.calls.append(url)
        result = self.handler(url)
        if isinstance(result, Exception):
            raise result
        return result


class UcasStaticExtractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_detail_fee_failure_returns_partial_row(self):
        listing_html = fixture("ucas_listing.html").replace(
            "Page 2 of 4",
            "Page 1 of 1",
        )

        def handler(url):
            if "/explore/search/" in url:
                return _FakeResponse(listing_html)
            return httpx.ConnectError(
                "detail unavailable",
                request=httpx.Request("GET", url),
            )

        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=computing",
            client=_FakeUcasClient(handler),
            max_pages=1,
            max_courses=1,
        )
        self.assertEqual(len(result.rows), 1)
        self.assertTrue(result.partial)
        self.assertEqual(
            result.rows[0].fee.fee_status,
            "fee_fetch_failed",
        )
        self.assertEqual(
            result.diagnostics["feeFetchFailureCount"],
            1,
        )

    async def test_direct_detail_url_returns_fee_only_partial_catalog_row(self):
        client = _FakeUcasClient(
            lambda _url: _FakeResponse(
                fixture("ucas_fee_international.html")
            )
        )
        url = "https://www.ucas.com/explore/courses/course-one/example"
        result = await extract_ucas(url, client=client)
        self.assertEqual(len(result.rows), 1)
        self.assertEqual(result.rows[0].program_name, "")
        self.assertEqual(result.rows[0].program_url, url)
        self.assertEqual(
            result.rows[0].fee.international_fee_amount,
            18750,
        )
        self.assertEqual(
            result.diagnostics["paginationStoppedReason"],
            "direct_detail",
        )


class UcasRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_ucas_route_returns_catalog_contract_without_generic_paths(self):
        original_extract_ucas = main.extract_ucas
        original_render = main.render
        original_catalog_model = main.run_catalog_model_extraction
        original_audit_model = main.run_programme_model_extraction

        row = UcasCourseRecord(
            program_name="Computer Science",
            university_name="Example University",
            program_url=(
                "https://www.ucas.com/explore/courses/course-one/"
                "computer-science?studyYear=2026"
            ),
            qualification="BSc (Hons)",
            duration="3 years",
            study_mode="Full-time",
            start_date_or_month="September 2026",
            location="Main Campus",
            ucas_tariff_raw="96 - 120 points",
            ucas_tariff_min=96,
            ucas_tariff_max=120,
            fee=UcasFeeData(
                international_fee_raw="£18,750",
                international_fee_amount=18750,
                preferred_fee_raw="£18,750",
                preferred_fee_amount=18750,
                preferred_fee_type="International",
                fee_status="international_fee_found",
                fee_basis="per_year",
                raw_fee_rows=[
                    {
                        "label": "International",
                        "fee_raw": "£18,750",
                        "fee_amount": 18750,
                        "year": "2026/27",
                        "raw": "International | £18,750 | 2026/27",
                    }
                ],
            ),
        )
        diagnostics = {
            "ucasMode": True,
            "ucasDetected": True,
            "ucasSeedType": "listing",
            "staticOnly": True,
            "llmUsed": False,
            "playwrightUsed": False,
            "listingPagesFetched": 1,
            "listingRowsFound": 1,
            "uniqueCourses": 1,
            "detailFeePagesAttempted": 1,
            "detailFeePagesFetched": 1,
            "feesFound": 1,
            "sameAcrossListedRegionsCount": 0,
            "internationalFeesFound": 1,
            "fallbackFeesUsed": 0,
            "noFeeProvidedCount": 0,
            "optionRequiredCount": 0,
            "feeFetchFailureCount": 0,
            "paginationStoppedReason": "last_page_reached",
            "errors": [],
            "warnings": [],
        }

        async def fake_ucas(_url):
            return UcasExtractionResult(
                rows=[row],
                diagnostics=diagnostics,
                warnings=[],
            )

        async def forbidden(*_args, **_kwargs):
            raise AssertionError("Generic Playwright/model path was called.")

        main.extract_ucas = fake_ucas
        main.render = forbidden
        main.run_catalog_model_extraction = forbidden
        main.run_programme_model_extraction = forbidden
        try:
            response = await main.extract(
                ExtractRequest(
                    url=(
                        "https://www.ucas.com/explore/search/courses"
                        "?query=computing"
                    ),
                    extractionMode="audit",
                ),
                authenticated_user={"email": "test@example.com"},
            )
        finally:
            main.extract_ucas = original_extract_ucas
            main.render = original_render
            main.run_catalog_model_extraction = original_catalog_model
            main.run_programme_model_extraction = original_audit_model

        self.assertEqual(response.extractionMode, "catalog")
        self.assertEqual(len(response.catalogRows), 1)
        self.assertEqual(len(response.programmes), 1)
        self.assertEqual(response.programmes, response.programs)
        self.assertFalse(response.llmUsed)
        self.assertFalse(response.playwrightUsed)
        self.assertTrue(response.ucasDiagnostics["ucasMode"])
        self.assertEqual(
            response.catalogRows[0].preferred_fee_amount,
            18750,
        )
        self.assertIn("ucasDiagnostics", response.model_dump())

    async def test_ucas_crawl_route_also_bypasses_generic_depth_one(self):
        original_extract_ucas = main.extract_ucas
        row = UcasCourseRecord(
            program_name="Law",
            program_url="https://www.ucas.com/explore/courses/law-id/law",
            fee=UcasFeeData(fee_status="no_fee_provided"),
        )

        async def fake_ucas(_url):
            return UcasExtractionResult(
                rows=[row],
                diagnostics={
                    "ucasMode": True,
                    "ucasDetected": True,
                    "ucasSeedType": "detail",
                    "staticOnly": True,
                    "llmUsed": False,
                    "playwrightUsed": False,
                    "errors": [],
                    "warnings": [],
                },
                warnings=[],
            )

        main.extract_ucas = fake_ucas
        try:
            response = await main.crawl(
                CrawlRequest(
                    url=(
                        "https://www.ucas.com/explore/courses/"
                        "law-id/law"
                    )
                ),
                authenticated_user={"email": "test@example.com"},
            )
        finally:
            main.extract_ucas = original_extract_ucas

        self.assertEqual(response.extractionMode, "catalog")
        self.assertEqual(len(response.catalogRows), 1)
        self.assertTrue(response.ucasMode)
        self.assertFalse(response.llmUsed)
        self.assertFalse(response.playwrightUsed)

    async def test_non_ucas_route_still_enters_generic_extractor(self):
        original_key = main.OPENROUTER_API_KEY
        original_render = main.render
        called = {"render": False}

        class GenericRouteReached(RuntimeError):
            pass

        async def fake_render(*_args, **_kwargs):
            called["render"] = True
            raise GenericRouteReached()

        main.OPENROUTER_API_KEY = "test-key"
        main.render = fake_render
        try:
            with self.assertRaises(GenericRouteReached):
                await main.extract(
                    ExtractRequest(url="https://example.edu/courses"),
                    authenticated_user={"email": "test@example.com"},
                )
        finally:
            main.OPENROUTER_API_KEY = original_key
            main.render = original_render

        self.assertTrue(called["render"])


if __name__ == "__main__":
    unittest.main()
