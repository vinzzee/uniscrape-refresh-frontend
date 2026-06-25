import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

from tests.test_depth_one import _install_import_stubs

_install_import_stubs()

import main
import processing.ucas as ucas_module
from config import UCAS_DETAIL_CONCURRENCY
from processing.ucas import (
    UcasCourseRecord,
    UcasExtractionResult,
    UcasFeeData,
    build_ucas_page_url,
    deduplicate_ucas_rows,
    detect_ucas_security_page,
    extract_ucas,
    is_ucas_url,
    normalize_ucas_listing_seed_url,
    parse_ucas_detail_page,
    parse_ucas_expected_result_count,
    parse_ucas_fee_page,
    parse_ucas_listing_page,
    parse_ucas_tariff,
)
from schemas import CrawlRequest, ExtractRequest


FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def synthetic_listing_page(
    *,
    total,
    current_page,
    total_pages,
    start_index,
    card_count,
    include_pagination_links=True,
):
    """Build explicitly synthetic UCAS-like HTML for pagination edge tests."""
    cards = []
    for index in range(start_index, start_index + card_count):
        cards.append(
            f"""
            <article class="card--course">
              <a href="/explore/courses/course-{index}/course-{index}?studyYear=2026"
                 title="Course {index}"></a>
              <div class="course-display">
                <p class="header__text">Course {index}</p>
                <p class="course-display__provider">Synthetic Provider</p>
                <div class="course-display__base-details">Campus {index}</div>
                <div class="course-display__top-details">
                  <span>BSc (Hons)</span><span>3 years</span>
                  <span>Full-time</span><span>September 2026</span>
                </div>
                <button class="course-display__tariff">UCAS Tariff: N/A</button>
              </div>
            </article>
            """
        )
    links = ""
    if include_pagination_links:
        links = "".join(
            (
                f'<a href="?page={page}" '
                f'aria-label="Page {page}">{page}</a>'
            )
            for page in range(1, total_pages + 1)
        )
        if current_page < total_pages:
            links += (
                f'<a href="?page={current_page + 1}" '
                'rel="next" aria-label="Next page">Next</a>'
            )
    return (
        "<html><body>"
        f"<p>Showing {start_index} - "
        f"{start_index + max(card_count - 1, 0)} of {total}</p>"
        f"<p>Page {current_page} of {total_pages}</p>"
        + "".join(cards)
        + f"<nav>{links}</nav></body></html>"
    )


class UcasDetectionAndPaginationTests(unittest.TestCase):
    def test_supported_ucas_urls_are_detected(self):
        urls = [
            "https://www.ucas.com/explore/search/courses?query=law",
            "https://www.ucas.com/explore/search/all?query=law",
            "https://www.ucas.com/explore/search/courses-beta?query=law",
            "https://www.ucas.com/explore/search/courses-beta-providers?query=law",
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
        parsed = parse_qs(urlparse(changed).query)
        self.assertEqual(parsed["page"], ["3"])
        self.assertEqual(parsed["query"], ["computer science"])
        self.assertEqual(
            parsed["refinementList[studyYear][0]"],
            ["2026"],
        )

    def test_provider_filter_is_preserved_exactly_across_pages(self):
        seed = (
            "https://www.ucas.com/explore/search/courses"
            "?query=law"
            "&refinementList%5Buniversity%5D%5B0%5D=University+of+Example"
            "&refinementList%5BstudyYear%5D%5B0%5D=2027"
            "&page=9"
        )
        for page in (1, 2, 3):
            parsed = parse_qs(
                urlparse(build_ucas_page_url(seed, page)).query
            )
            self.assertEqual(parsed["page"], [str(page)])
            self.assertEqual(
                parsed["refinementList[university][0]"],
                ["University of Example"],
            )
            self.assertEqual(
                parsed["refinementList[studyYear][0]"],
                ["2027"],
            )

    def test_listing_seed_normalizes_existing_page_to_one(self):
        normalized = normalize_ucas_listing_seed_url(
            "https://www.ucas.com/explore/search/courses"
            "?query=law&page=7"
        )
        self.assertEqual(
            parse_qs(urlparse(normalized).query)["page"],
            ["1"],
        )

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

    def test_security_page_detector_is_conservative(self):
        challenge = detect_ucas_security_page(
            fixture("ucas_security_challenge.html"),
            status_code=200,
        )
        self.assertTrue(challenge.detected)
        self.assertIn("just", challenge.reason)
        self.assertTrue(
            detect_ucas_security_page("", status_code=403).detected
        )
        self.assertFalse(
            detect_ucas_security_page(
                "<html><body>Service unavailable</body></html>",
                status_code=503,
            ).detected
        )

    def test_detail_concurrency_default_is_polite(self):
        self.assertEqual(UCAS_DETAIL_CONCURRENCY, 1)


class UcasListingParserTests(unittest.TestCase):
    def test_expected_result_count_parser_handles_ucas_wording(self):
        cases = [
            ("337 results", 337),
            ("Show 337 Courses", 337),
            ("Showing 1 - 24 of 337", 337),
            ("Showing 25 to 48 of 1,204", 1204),
            ("Page 2 of 17", None),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(
                    parse_ucas_expected_result_count(text),
                    expected,
                )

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

    def test_twenty_four_card_fixture_produces_exactly_twenty_four_rows(self):
        parsed = parse_ucas_listing_page(
            fixture("ucas_listing_24.html"),
            "https://www.ucas.com/explore/search/courses?page=1",
            1,
        )
        self.assertEqual(parsed.cards_seen, 24)
        self.assertEqual(len(parsed.rows), 24)
        self.assertEqual(parsed.cards_without_rows, 0)
        self.assertEqual(parsed.expected_result_count, 24)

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
        self.assertEqual(parse_ucas_tariff("0"), (0, 0))
        self.assertEqual(parse_ucas_tariff("112-128"), (112, 128))
        self.assertEqual(parse_ucas_tariff("N/A"), (None, None))
        self.assertEqual(parse_ucas_tariff("around 112 points"), (None, None))

    def test_tariff_raw_zero_and_na_are_preserved_exactly(self):
        html = """
        <article class="card--course">
          <a href="/explore/courses/zero/zero" title="Zero Tariff"></a>
          <div class="course-display">
            <p class="header__text">Zero Tariff</p>
            <button class="course-display__tariff">UCAS Tariff: 0</button>
          </div>
        </article>
        <article class="card--course">
          <a href="/explore/courses/na/na" title="NA Tariff"></a>
          <div class="course-display">
            <p class="header__text">NA Tariff</p>
            <button class="course-display__tariff">UCAS Tariff: N/A</button>
          </div>
        </article>
        """
        parsed = parse_ucas_listing_page(
            html,
            "https://www.ucas.com/explore/search/courses?page=1",
            1,
        )
        self.assertEqual(parsed.rows[0].ucas_tariff_raw, "0")
        self.assertEqual(parsed.rows[0].ucas_tariff_min, 0)
        self.assertEqual(parsed.rows[0].ucas_tariff_max, 0)
        self.assertEqual(parsed.rows[1].ucas_tariff_raw, "N/A")
        self.assertIsNone(parsed.rows[1].ucas_tariff_min)
        self.assertIsNone(parsed.rows[1].ucas_tariff_max)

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

    def test_explicit_pagination_links_are_discovered_with_filters(self):
        html = synthetic_listing_page(
            total=58,
            current_page=1,
            total_pages=3,
            start_index=1,
            card_count=2,
        )
        source = (
            "https://www.ucas.com/explore/search/courses"
            "?query=law&refinementList%5Buniversity%5D%5B0%5D=Example"
            "&page=1"
        )
        parsed = parse_ucas_listing_page(html, source, 1)
        self.assertEqual(parsed.pagination_page_numbers, [1, 2, 3])
        self.assertEqual(parsed.next_page_number, 2)
        self.assertEqual(parsed.pagination_signal_source, "explicit_links")
        page_two_query = parse_qs(
            urlparse(parsed.pagination_page_urls[2]).query
        )
        self.assertEqual(page_two_query["page"], ["2"])
        self.assertEqual(
            page_two_query["refinementList[university][0]"],
            ["Example"],
        )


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

    def test_fee_table_without_amount_is_terminal_no_amount_status(self):
        fee = parse_ucas_fee_page(fixture("ucas_fee_table_no_amount.html"))
        self.assertEqual(fee.fee_status, "fee_table_present_no_amount")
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
        self.assertEqual(fee.fee_status, "fee_table_present_no_amount")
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
        self.assertEqual(fee.fee_status, "home_fee_fallback")
        self.assertEqual(fee.preferred_fee_amount, 9535)
        self.assertEqual(
            fee.preferred_fee_type,
            "home_fee_fallback:Home",
        )


class UcasDirectDetailParserTests(unittest.TestCase):
    def test_direct_detail_fixture_populates_course_metadata(self):
        url = (
            "https://www.ucas.com/explore/courses/e5bba650/"
            "accountancy-and-finance-with-placement?studyYear=2026"
        )
        row = parse_ucas_detail_page(
            fixture("ucas_detail_direct.html"),
            url,
        )

        self.assertEqual(
            row.program_name,
            "Accountancy and Finance with Placement",
        )
        self.assertEqual(
            row.university_name,
            "Cardiff Metropolitan University",
        )
        self.assertEqual(row.qualification, "BA (Hons)")
        self.assertEqual(row.duration, "4 years")
        self.assertEqual(row.study_mode, "Full-time sandwich")
        self.assertEqual(row.start_date_or_month, "September 2026")
        self.assertEqual(row.location, "Llandaff Campus")
        self.assertEqual(
            row.awarded_by,
            "Cardiff Metropolitan University",
        )
        self.assertEqual(row.ucas_tariff_raw, "112 - 128 points")
        self.assertEqual(row.ucas_tariff_min, 112)
        self.assertEqual(row.ucas_tariff_max, 128)
        self.assertEqual(
            row.ucas_tariff_source,
            "detail_entry_requirements_ucas_tariff",
        )


class _FakeResponse:
    def __init__(
        self,
        text,
        status_code=200,
        url="https://www.ucas.com/",
        headers=None,
    ):
        self.text = text
        self.status_code = status_code
        self.url = url
        self.headers = headers or {}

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
        self.kwargs = []

    async def get(self, url, **kwargs):
        self.calls.append(url)
        self.kwargs.append(kwargs)
        result = self.handler(url)
        if isinstance(result, Exception):
            raise result
        return result


class UcasStaticExtractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_small_single_page_providers_validate_complete(self):
        for count in (5, 13):
            with self.subTest(count=count):
                listing_html = synthetic_listing_page(
                    total=count,
                    current_page=1,
                    total_pages=1,
                    start_index=1,
                    card_count=count,
                )
                client = _FakeUcasClient(
                    lambda url, html=listing_html: _FakeResponse(
                        html
                        if "/explore/search/" in url
                        else fixture("ucas_fee_none.html")
                    )
                )
                result = await extract_ucas(
                    "https://www.ucas.com/explore/search/courses"
                    "?query=small-provider",
                    client=client,
                    max_pages=3,
                    max_courses=30,
                )
                self.assertEqual(len(result.rows), count)
                self.assertTrue(result.diagnostics["ucasComplete"])
                self.assertTrue(
                    result.diagnostics["paginationComplete"]
                )
                self.assertEqual(
                    result.diagnostics["listingPagesExpected"],
                    1,
                )
                self.assertEqual(
                    result.diagnostics["listingPagesFetched"],
                    1,
                )

    async def test_fifty_eight_results_fetches_all_three_pages(self):
        pages = {
            1: synthetic_listing_page(
                total=58,
                current_page=1,
                total_pages=3,
                start_index=1,
                card_count=24,
            ),
            2: synthetic_listing_page(
                total=58,
                current_page=2,
                total_pages=3,
                start_index=25,
                card_count=24,
            ),
            3: synthetic_listing_page(
                total=58,
                current_page=3,
                total_pages=3,
                start_index=49,
                card_count=10,
            ),
        }

        def handler(url):
            if "/explore/search/" not in url:
                return _FakeResponse(fixture("ucas_fee_none.html"))
            page = int(parse_qs(urlparse(url).query)["page"][0])
            return _FakeResponse(pages[page])

        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses"
            "?query=provider"
            "&refinementList%5Buniversity%5D%5B0%5D=Example"
            "&page=9",
            client=_FakeUcasClient(handler),
            max_pages=3,
            max_courses=100,
        )
        self.assertEqual(len(result.rows), 58)
        self.assertTrue(result.diagnostics["ucasComplete"])
        self.assertEqual(
            result.diagnostics["listingPageNumbersAttempted"],
            [1, 2, 3],
        )
        self.assertEqual(result.diagnostics["listingPagesFetched"], 3)
        self.assertEqual(result.diagnostics["listingPagesParsed"], 3)
        self.assertEqual(result.diagnostics["parsedTotalPages"], 3)
        self.assertEqual(
            [stat["cardsParsed"] for stat in result.diagnostics["listingPageStats"]],
            [24, 24, 10],
        )
        for page_url in result.diagnostics["listingPageUrls"]:
            query = parse_qs(urlparse(page_url).query)
            self.assertEqual(
                query["refinementList[university][0]"],
                ["Example"],
            )

    async def test_fifty_results_accepts_two_row_final_page(self):
        page_counts = {1: 24, 2: 24, 3: 2}
        starts = {1: 1, 2: 25, 3: 49}

        def handler(url):
            if "/explore/search/" not in url:
                return _FakeResponse(fixture("ucas_fee_none.html"))
            page = int(parse_qs(urlparse(url).query)["page"][0])
            return _FakeResponse(
                synthetic_listing_page(
                    total=50,
                    current_page=page,
                    total_pages=3,
                    start_index=starts[page],
                    card_count=page_counts[page],
                )
            )

        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=provider",
            client=_FakeUcasClient(handler),
            max_pages=3,
            max_courses=60,
        )
        self.assertEqual(len(result.rows), 50)
        self.assertTrue(result.diagnostics["ucasComplete"])
        self.assertEqual(
            [stat["cardsParsed"] for stat in result.diagnostics["listingPageStats"]],
            [24, 24, 2],
        )

    async def test_partial_nonfinal_page_is_incomplete_when_unreconciled(self):
        client = _FakeUcasClient(
            lambda url: _FakeResponse(
                synthetic_listing_page(
                    total=58,
                    current_page=1,
                    total_pages=3,
                    start_index=1,
                    card_count=9,
                )
                if "/explore/search/" in url
                else fixture("ucas_fee_none.html")
            )
        )
        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=provider",
            client=client,
            max_pages=1,
            max_courses=100,
        )
        self.assertEqual(len(result.rows), 9)
        self.assertFalse(result.diagnostics["ucasComplete"])
        self.assertTrue(result.diagnostics["paginationCapped"])
        self.assertEqual(
            result.diagnostics["paginationStoppedReason"],
            "max_page_cap_reached",
        )

    async def test_seed_page_is_normalized_to_page_one(self):
        listing_html = synthetic_listing_page(
            total=1,
            current_page=1,
            total_pages=1,
            start_index=1,
            card_count=1,
        )
        client = _FakeUcasClient(
            lambda url: _FakeResponse(
                listing_html
                if "/explore/search/" in url
                else fixture("ucas_fee_none.html")
            )
        )
        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses"
            "?query=law&page=7"
            "&refinementList%5Buniversity%5D%5B0%5D=Example",
            client=client,
            max_pages=2,
            max_courses=10,
        )
        first_query = parse_qs(urlparse(client.calls[0]).query)
        self.assertEqual(first_query["page"], ["1"])
        self.assertEqual(
            first_query["refinementList[university][0]"],
            ["Example"],
        )
        self.assertEqual(result.diagnostics["requestedSeedPage"], 7)
        first_headers = client.kwargs[0]["headers"]
        self.assertIn("Mozilla", first_headers["User-Agent"])
        self.assertIn("text/html", first_headers["Accept"])
        self.assertIn("en-GB", first_headers["Accept-Language"])
        self.assertTrue(
            any(
                "Referer" in kwargs.get("headers", {})
                for kwargs in client.kwargs
            )
        )

    async def test_repeated_page_url_stops_safely(self):
        listing_html = synthetic_listing_page(
            total=4,
            current_page=1,
            total_pages=3,
            start_index=1,
            card_count=2,
            include_pagination_links=False,
        )
        original_builder = ucas_module.build_ucas_page_url

        def repeated_builder(seed_url, _page_number):
            return original_builder(seed_url, 1)

        ucas_module.build_ucas_page_url = repeated_builder
        try:
            result = await extract_ucas(
                "https://www.ucas.com/explore/search/courses?query=repeat",
                client=_FakeUcasClient(
                    lambda url: _FakeResponse(
                        listing_html
                        if "/explore/search/" in url
                        else fixture("ucas_fee_none.html")
                    )
                ),
                max_pages=3,
                max_courses=10,
            )
        finally:
            ucas_module.build_ucas_page_url = original_builder
        self.assertEqual(
            result.diagnostics["paginationStoppedReason"],
            "page_url_repeated",
        )
        self.assertFalse(result.diagnostics["ucasComplete"])
        self.assertEqual(
            result.diagnostics["listingPageStats"][-1]["fetchStatus"],
            "repeated",
        )

    async def test_repeated_full_page_course_set_stops_safely(self):
        def handler(url):
            if "/explore/search/" not in url:
                return _FakeResponse(fixture("ucas_fee_none.html"))
            page = int(parse_qs(urlparse(url).query)["page"][0])
            # Both pages intentionally expose the exact same two URLs.
            return _FakeResponse(
                synthetic_listing_page(
                    total=4,
                    current_page=page,
                    total_pages=2,
                    start_index=1,
                    card_count=2,
                )
            )

        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=repeat",
            client=_FakeUcasClient(handler),
            max_pages=3,
            max_courses=10,
        )
        self.assertEqual(
            result.diagnostics["paginationStoppedReason"],
            "repeated_full_page_course_url_set",
        )
        self.assertFalse(result.diagnostics["ucasComplete"])
        self.assertEqual(result.diagnostics["rowsOutput"], 2)
        self.assertEqual(result.diagnostics["duplicateRowsSkipped"], 2)

    async def test_provider_search_url_returns_clear_diagnostic(self):
        result = await extract_ucas(
            "https://www.ucas.com/explore/search/"
            "courses-beta-providers?query=example"
        )
        self.assertEqual(result.rows, [])
        self.assertTrue(result.partial)
        self.assertEqual(
            result.diagnostics["paginationStoppedReason"],
            "not_course_listing_url",
        )
        self.assertTrue(
            any(
                "provider-directory" in error
                for error in result.diagnostics["validationErrors"]
            )
        )

    async def test_failed_listing_page_records_http_status(self):
        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=failure",
            client=_FakeUcasClient(
                lambda _url: _FakeResponse("", status_code=503)
            ),
            max_pages=1,
            max_courses=10,
            max_consecutive_failures=1,
        )
        stat = result.diagnostics["listingPageStats"][0]
        self.assertEqual(stat["fetchStatus"], "failed")
        self.assertEqual(stat["httpStatus"], 503)
        self.assertFalse(result.diagnostics["ucasComplete"])

    async def test_security_listing_page_stops_with_blocked_diagnostics(self):
        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=blocked",
            client=_FakeUcasClient(
                lambda _url: _FakeResponse(
                    fixture("ucas_security_challenge.html"),
                    status_code=200,
                    url="https://www.ucas.com/cdn-cgi/challenge",
                )
            ),
            max_pages=2,
            max_courses=10,
        )
        self.assertEqual(result.rows, [])
        self.assertTrue(result.partial)
        self.assertEqual(
            result.diagnostics["paginationStoppedReason"],
            "security_page_detected",
        )
        self.assertTrue(result.diagnostics["securityPageDetected"])
        self.assertEqual(result.diagnostics["blockedListingPageCount"], 1)
        stat = result.diagnostics["listingPageStats"][0]
        self.assertEqual(stat["fetchStatus"], "blocked")
        self.assertTrue(stat["fetchAttempted"])
        self.assertTrue(stat["securityPageDetected"])
        self.assertEqual(stat["finalUrl"], "https://www.ucas.com/cdn-cgi/challenge")

    async def test_page_two_rate_limit_preserves_page_one_and_skips_fees(self):
        page_one = synthetic_listing_page(
            total=50,
            current_page=1,
            total_pages=3,
            start_index=1,
            card_count=24,
        )
        call_counts = {"page2": 0}

        def handler(url):
            if "/explore/search/" in url:
                page = int(parse_qs(urlparse(url).query)["page"][0])
                if page == 1:
                    return _FakeResponse(page_one)
                call_counts["page2"] += 1
                return _FakeResponse(
                    fixture("ucas_security_challenge.html"),
                    status_code=429,
                    url="https://www.ucas.com/cdn-cgi/challenge",
                    headers={"Retry-After": "2"},
                )
            raise AssertionError("Detail fees should be skipped after listing block")

        client = _FakeUcasClient(handler)
        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=cardiff",
            client=client,
            max_pages=3,
            max_courses=100,
        )
        self.assertEqual(len(result.rows), 24)
        self.assertTrue(result.partial)
        self.assertFalse(result.diagnostics["ucasComplete"])
        self.assertTrue(result.diagnostics["paginationBlocked"])
        self.assertTrue(result.diagnostics["ucasRateLimited"])
        self.assertEqual(
            result.diagnostics["rateLimitFirstDetectedAtPhase"],
            "listing",
        )
        self.assertEqual(result.diagnostics["rateLimitHttpStatus"], 429)
        self.assertEqual(result.diagnostics["rateLimitRetryAfter"], 2)
        self.assertEqual(result.diagnostics["rateLimitStoppedPhase"], "listing")
        self.assertEqual(
            result.diagnostics["feePhaseStoppedReason"],
            "listing_rate_limited_fee_phase_skipped",
        )
        self.assertEqual(result.diagnostics["listingPagesFetched"], 1)
        self.assertEqual(result.diagnostics["rowsOutput"], 24)
        self.assertEqual(result.diagnostics["detailFeePagesAttempted"], 0)
        self.assertEqual(
            result.diagnostics["feeFetchSkippedDueToListingBlockCount"],
            24,
        )
        self.assertEqual(call_counts["page2"], 2)
        page_two_stat = result.diagnostics["listingPageStats"][1]
        self.assertEqual(page_two_stat["fetchStatus"], "blocked")
        self.assertEqual(page_two_stat["retryCount"], 1)
        self.assertTrue(page_two_stat["backoffApplied"])
        self.assertEqual(page_two_stat["retryAfter"], 2)
        self.assertTrue(
            all(
                row.fee.fee_status
                == "fee_not_attempted_due_to_listing_block"
                for row in result.rows
            )
        )
        self.assertEqual(len(result.diagnostics["feePageStats"]), 24)
        self.assertTrue(
            all(
                not stat["fetchAttempted"]
                and stat["parsedFeeStatus"]
                == "fee_not_attempted_due_to_listing_block"
                for stat in result.diagnostics["feePageStats"]
            )
        )

    async def test_twenty_four_rows_reconcile_and_validate_complete(self):
        client = _FakeUcasClient(
            lambda url: _FakeResponse(
                fixture("ucas_listing_24.html")
                if "/explore/search/" in url
                else fixture("ucas_fee_none.html")
            )
        )
        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=provider",
            client=client,
            max_pages=2,
            max_courses=30,
        )
        self.assertEqual(len(result.rows), 24)
        self.assertFalse(result.partial)
        self.assertTrue(result.diagnostics["ucasComplete"])
        self.assertEqual(
            result.diagnostics["ucasValidationStatus"],
            "complete",
        )
        self.assertEqual(result.diagnostics["expectedResultCount"], 24)
        self.assertEqual(result.diagnostics["listingCardsParsed"], 24)
        self.assertEqual(result.diagnostics["rowsOutput"], 24)
        self.assertEqual(result.diagnostics["feeDetailsAttempted"], 24)
        self.assertEqual(result.diagnostics["noFeeProvidedCount"], 24)

    async def test_missing_mandatory_field_marks_validation_incomplete(self):
        listing_html = """
        <p>1 result</p>
        <article class="card--course">
          <a href="/explore/courses/missing-name/course"></a>
          <div class="course-display">
            <button class="course-display__tariff">UCAS Tariff: N/A</button>
          </div>
        </article>
        """
        client = _FakeUcasClient(
            lambda url: _FakeResponse(
                listing_html
                if "/explore/search/" in url
                else fixture("ucas_fee_none.html")
            )
        )
        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=missing",
            client=client,
            max_pages=2,
            max_courses=10,
        )
        self.assertEqual(len(result.rows), 1)
        self.assertFalse(result.diagnostics["ucasComplete"])
        self.assertEqual(
            result.diagnostics["ucasValidationStatus"],
            "missing_required_fields",
        )
        self.assertEqual(
            result.diagnostics["missingProgramNameCount"],
            1,
        )
        self.assertIn(
            "missing_program_name",
            result.rows[0].validation_errors,
        )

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
        self.assertFalse(result.diagnostics["ucasComplete"])

    async def test_one_fee_fetch_failure_preserves_all_rows_and_fails_validation(self):
        listing_html = "<p>2 results</p>" + fixture("ucas_listing.html")

        def handler(url):
            if "/explore/search/" in url:
                return _FakeResponse(listing_html)
            if "course-two" in url:
                return httpx.ConnectError(
                    "detail unavailable",
                    request=httpx.Request("GET", url),
                )
            return _FakeResponse(fixture("ucas_fee_none.html"))

        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=computing",
            client=_FakeUcasClient(handler),
            max_pages=2,
            max_courses=10,
        )
        self.assertEqual(len(result.rows), 2)
        self.assertTrue(result.partial)
        self.assertEqual(
            result.diagnostics["ucasValidationStatus"],
            "fee_failures",
        )
        self.assertEqual(result.diagnostics["feeFetchFailedCount"], 1)
        self.assertEqual(
            [row.fee.fee_status for row in result.rows],
            ["no_fee_provided", "fee_fetch_failed"],
        )

    async def test_fee_parse_failure_marks_run_incomplete(self):
        listing_html = """
        <p>1 result</p>
        <article class="card--course">
          <a href="/explore/courses/one/course" title="Course One"></a>
          <div class="course-display">
            <p class="header__text">Course One</p>
            <button class="course-display__tariff">UCAS Tariff: 96 points</button>
          </div>
        </article>
        """
        client = _FakeUcasClient(
            lambda url: _FakeResponse(
                listing_html
                if "/explore/search/" in url
                else """
                <section id="fees-and-funding">
                  <h2>Fees and funding</h2>
                  <p>International students may be eligible for a
                  Â£6,000 scholarship.</p>
                </section>
                """
            )
        )
        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=one",
            client=client,
            max_pages=2,
            max_courses=10,
        )
        self.assertEqual(
            result.rows[0].fee.fee_status,
            "fee_parse_failed",
        )
        self.assertEqual(result.diagnostics["feeParseFailedCount"], 1)
        self.assertEqual(
            result.diagnostics["ucasValidationStatus"],
            "fee_failures",
        )

    async def test_no_fee_and_option_required_are_valid_fee_outcomes(self):
        listing_html = (
            "<p>2 results</p>"
            + fixture("ucas_listing.html").replace(
                "Page 2 of 4",
                "Page 1 of 1",
            )
        )

        def handler(url):
            if "/explore/search/" in url:
                return _FakeResponse(listing_html)
            if "course-one" in url:
                return _FakeResponse(fixture("ucas_fee_none.html"))
            return _FakeResponse(fixture("ucas_fee_option_required.html"))

        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=computing",
            client=_FakeUcasClient(handler),
            max_pages=2,
            max_courses=10,
        )
        self.assertTrue(result.diagnostics["ucasComplete"])
        self.assertEqual(result.diagnostics["noFeeProvidedCount"], 1)
        self.assertEqual(result.diagnostics["optionRequiredCount"], 1)
        self.assertEqual(result.diagnostics["feeParseFailedCount"], 0)
        self.assertEqual(result.diagnostics["detailFeePagesAttempted"], 2)
        self.assertEqual(result.diagnostics["detailFeePagesSucceeded"], 2)
        self.assertEqual(len(result.diagnostics["feePageStats"]), 2)
        self.assertTrue(
            all(
                stat["fetchAttempted"]
                and stat["fetchStatus"] == "fetched"
                and stat["feeSectionFound"]
                for stat in result.diagnostics["feePageStats"]
            )
        )

    async def test_security_detail_page_marks_blocked_fee_fetch_not_no_fee(self):
        listing_html = synthetic_listing_page(
            total=1,
            current_page=1,
            total_pages=1,
            start_index=1,
            card_count=1,
        )

        def handler(url):
            if "/explore/search/" in url:
                return _FakeResponse(listing_html)
            return _FakeResponse(
                fixture("ucas_security_challenge.html"),
                status_code=200,
                url="https://www.ucas.com/cdn-cgi/challenge",
            )

        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=blocked-fee",
            client=_FakeUcasClient(handler),
            max_pages=2,
            max_courses=10,
        )
        self.assertEqual(len(result.rows), 1)
        self.assertEqual(result.rows[0].fee.fee_status, "fee_fetch_failed")
        self.assertEqual(result.diagnostics["noFeeProvidedCount"], 0)
        self.assertEqual(result.diagnostics["feeFetchFailedCount"], 1)
        self.assertTrue(result.diagnostics["securityPageDetected"])
        self.assertEqual(result.diagnostics["blockedFeePageCount"], 1)
        self.assertFalse(result.diagnostics["ucasComplete"])
        fee_stat = result.diagnostics["feePageStats"][0]
        self.assertEqual(fee_stat["fetchStatus"], "blocked")
        self.assertTrue(fee_stat["securityPageDetected"])
        self.assertFalse(fee_stat["feeSectionFound"])
        self.assertEqual(fee_stat["parsedFeeStatus"], "fee_fetch_failed")

    async def test_repeated_detail_rate_limit_stops_fee_phase_early(self):
        listing_html = synthetic_listing_page(
            total=7,
            current_page=1,
            total_pages=1,
            start_index=1,
            card_count=7,
        )
        detail_calls = []

        def handler(url):
            if "/explore/search/" in url:
                return _FakeResponse(listing_html)
            detail_calls.append(url)
            return _FakeResponse(
                fixture("ucas_security_challenge.html"),
                status_code=429,
                url="https://www.ucas.com/cdn-cgi/challenge",
                headers={"Retry-After": "1"},
            )

        client = _FakeUcasClient(handler)
        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=fees",
            client=client,
            max_pages=2,
            max_courses=10,
        )
        self.assertEqual(len(result.rows), 7)
        self.assertEqual(len(detail_calls), 2)
        self.assertEqual(result.diagnostics["detailFeePagesAttempted"], 1)
        self.assertEqual(result.diagnostics["feeFetchFailedCount"], 1)
        self.assertEqual(
            result.diagnostics["feeFetchSkippedDueToRateLimitCount"],
            6,
        )
        self.assertEqual(result.diagnostics["rateLimitStoppedPhase"], "fee")
        self.assertEqual(
            result.diagnostics["feePhaseStoppedReason"],
            "detail_rate_limit_safety_stop",
        )
        self.assertTrue(result.diagnostics["ucasRateLimited"])
        self.assertEqual(result.diagnostics["blockedFeePageCount"], 1)
        self.assertEqual(
            [row.fee.fee_status for row in result.rows],
            [
                "fee_fetch_failed",
                "fee_not_attempted_due_to_rate_limit",
                "fee_not_attempted_due_to_rate_limit",
                "fee_not_attempted_due_to_rate_limit",
                "fee_not_attempted_due_to_rate_limit",
                "fee_not_attempted_due_to_rate_limit",
                "fee_not_attempted_due_to_rate_limit",
            ],
        )
        self.assertEqual(len(result.diagnostics["feePageStats"]), 7)
        self.assertEqual(
            result.diagnostics["feePageStats"][0]["retryCount"],
            1,
        )
        self.assertEqual(
            result.diagnostics["feePageStats"][0]["configuredDelayMs"],
            ucas_module.UCAS_DETAIL_DELAY_MS,
        )
        self.assertIn(
            "/explore/search/courses",
            client.kwargs[1]["headers"]["Referer"],
        )
        self.assertEqual(
            result.diagnostics["feePageStats"][1]["parsedFeeStatus"],
            "fee_not_attempted_due_to_rate_limit",
        )
        self.assertFalse(result.diagnostics["feePageStats"][1]["fetchAttempted"])
        self.assertFalse(result.diagnostics["ucasComplete"])

    async def test_capped_pagination_is_incomplete(self):
        client = _FakeUcasClient(
            lambda url: _FakeResponse(
                fixture("ucas_listing_24.html")
                if "/explore/search/" in url
                else fixture("ucas_fee_none.html")
            )
        )
        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=provider",
            client=client,
            max_pages=1,
            max_courses=5,
        )
        self.assertEqual(len(result.rows), 5)
        self.assertTrue(result.partial)
        self.assertTrue(result.diagnostics["paginationCapped"])
        self.assertFalse(result.diagnostics["ucasComplete"])
        self.assertEqual(
            result.diagnostics["paginationStoppedReason"],
            "max_course_cap_reached",
        )

    async def test_expected_count_mismatch_has_explicit_status(self):
        listing_html = "<p>3 results</p>" + fixture("ucas_listing.html")
        client = _FakeUcasClient(
            lambda url: _FakeResponse(
                listing_html
                if "/explore/search/" in url
                else fixture("ucas_fee_none.html")
            )
        )
        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=computing",
            client=client,
            max_pages=1,
            max_courses=10,
        )
        self.assertEqual(result.diagnostics["expectedResultCount"], 3)
        self.assertEqual(result.diagnostics["rowsOutput"], 2)
        self.assertEqual(
            result.diagnostics["ucasValidationStatus"],
            "count_mismatch",
        )
        self.assertFalse(result.diagnostics["ucasComplete"])

    async def test_zero_cards_before_known_last_page_is_incomplete(self):
        page_one = """
        <p>Page 1 of 3</p>
        <article class="card--course">
          <a href="/explore/courses/one/course" title="Course One"></a>
          <div class="course-display">
            <p class="header__text">Course One</p>
            <button class="course-display__tariff">UCAS Tariff: N/A</button>
          </div>
        </article>
        """
        page_two = "<p>Page 2 of 3</p><main>No course cards</main>"

        def handler(url):
            if "/explore/search/" not in url:
                return _FakeResponse(fixture("ucas_fee_none.html"))
            return _FakeResponse(page_two if "page=2" in url else page_one)

        result = await extract_ucas(
            "https://www.ucas.com/explore/search/courses?query=gap",
            client=_FakeUcasClient(handler),
            max_pages=3,
            max_courses=10,
        )
        self.assertEqual(
            result.diagnostics["paginationStoppedReason"],
            "premature_empty_page",
        )
        self.assertEqual(
            result.diagnostics["ucasValidationStatus"],
            "incomplete",
        )
        self.assertFalse(result.diagnostics["ucasComplete"])

    async def test_direct_detail_url_returns_populated_catalog_row(self):
        client = _FakeUcasClient(
            lambda url: _FakeResponse(
                fixture("ucas_detail_direct.html"),
                url=url,
            )
        )
        url = (
            "https://www.ucas.com/explore/courses/e5bba650/"
            "accountancy-and-finance-with-placement?studyYear=2026"
        )
        result = await extract_ucas(url, client=client)
        self.assertEqual(len(result.rows), 1)
        self.assertEqual(
            result.rows[0].program_name,
            "Accountancy and Finance with Placement",
        )
        self.assertEqual(
            result.rows[0].university_name,
            "Cardiff Metropolitan University",
        )
        self.assertEqual(result.rows[0].program_url, url)
        self.assertEqual(
            result.rows[0].fee.international_fee_amount,
            16000,
        )
        self.assertEqual(result.rows[0].ucas_tariff_min, 112)
        self.assertEqual(
            result.rows[0].ucas_tariff_source,
            "detail_entry_requirements_ucas_tariff",
        )
        self.assertEqual(
            result.diagnostics["paginationStoppedReason"],
            "direct_detail",
        )
        self.assertEqual(result.diagnostics["detailFeePagesAttempted"], 1)
        self.assertEqual(result.diagnostics["detailFeePagesSucceeded"], 1)
        self.assertEqual(result.diagnostics["feePageStats"][0]["fetchStatus"], "fetched")
        self.assertTrue(result.diagnostics["ucasComplete"])
        self.assertEqual(
            result.diagnostics["ucasValidationStatus"],
            "complete",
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
            "ucasComplete": True,
            "ucasValidationStatus": "complete",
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
        self.assertTrue(response.ucasComplete)
        self.assertFalse(response.partial)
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
