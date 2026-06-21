import sys
import types
import unittest
import inspect
import time
from datetime import datetime, timezone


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
            def __init__(self, status_code=500, detail="", headers=None):
                self.status_code = status_code
                self.detail = detail
                self.headers = headers
                super().__init__(detail)

        fastapi.FastAPI = DummyApp
        fastapi.Depends = lambda dependency=None: dependency
        fastapi.Header = lambda default="": default
        fastapi.HTTPException = DummyHttpException
        sys.modules["fastapi"] = fastapi

        middleware = types.ModuleType("fastapi.middleware")
        cors = types.ModuleType("fastapi.middleware.cors")
        cors.CORSMiddleware = object
        sys.modules["fastapi.middleware"] = middleware
        sys.modules["fastapi.middleware.cors"] = cors

        security = types.ModuleType("fastapi.security")

        class DummyCredentials:
            def __init__(self, scheme="", credentials=""):
                self.scheme = scheme
                self.credentials = credentials

        class DummyBearer:
            def __init__(self, *args, **kwargs):
                pass

        security.HTTPAuthorizationCredentials = DummyCredentials
        security.HTTPBearer = DummyBearer
        sys.modules["fastapi.security"] = security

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
from processing.compaction import (
    VERBATIM_DESCRIPTION_BEGIN,
    compact_detail_markdown_for_extraction,
    extract_preserved_description_html,
)
from parsers.audit_parser import enforce_verbatim_programme_descriptions
from processing.enrichment import (
    build_cross_programme_enrichment_plan,
    build_programme_scope_context,
    canonicalize_enrichment_url,
    classify_enrichment_candidate,
    classify_field_enrichment_page_type,
    extract_scoped_rules_from_snippets,
    match_scoped_enrichment_rule,
    select_field_enrichment_links,
    split_enrichment_snippets,
)
from processing.normalization import clean_programme_title
from schemas import (
    CatalogCourseRow,
    CrawlProgrammeCandidate,
    CrawlRequest,
    CrawlResponse,
    ExtractedProgram,
    ExtractRequest,
    ScopedEnrichmentRule,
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
    def build_response_meta(
        self,
        *,
        extraction_mode="audit",
        extract_details=False,
        partial=False,
        catalog_rows=None,
        programmes=None,
        candidate_count=0,
    ):
        return main.build_extraction_response_meta(
            source_seed_url="https://example.edu/courses/",
            canonical_seed_url="https://example.edu/courses/",
            extraction_mode=extraction_mode,
            extract_details_requested=extract_details,
            debug_requested=False,
            partial=partial,
            catalog_rows=catalog_rows or [],
            programmes=programmes or [],
            candidate_count=candidate_count,
            started_at=datetime.now(timezone.utc),
            started_monotonic=time.monotonic(),
        )

    def test_catalog_response_metadata_counts_final_rows(self):
        rows = [
            CatalogCourseRow(courseName=f"Course {index}")
            for index in range(9)
        ]
        meta = self.build_response_meta(
            extraction_mode="catalog",
            catalog_rows=rows,
            candidate_count=9,
        )

        self.assertEqual(meta.extractionMode, "catalog")
        self.assertEqual(meta.rowCount, 9)
        self.assertEqual(meta.catalogRowCount, 9)
        self.assertEqual(meta.programmeCount, 0)
        self.assertEqual(meta.candidateCount, 9)

    def test_audit_response_metadata_counts_final_programmes(self):
        programmes = [
            ExtractedProgram(name=f"Programme {index}")
            for index in range(3)
        ]
        meta = self.build_response_meta(
            extraction_mode="audit",
            programmes=programmes,
        )

        self.assertEqual(meta.extractionMode, "audit")
        self.assertEqual(meta.rowCount, 3)
        self.assertEqual(meta.programmeCount, 3)
        self.assertEqual(meta.catalogRowCount, 0)

    def test_depth_one_response_metadata_records_request(self):
        meta = self.build_response_meta(extract_details=True)

        self.assertTrue(meta.extractDetailsRequested)

    def test_normal_response_metadata_records_no_depth_one_request(self):
        meta = self.build_response_meta(extract_details=False)

        self.assertFalse(meta.extractDetailsRequested)

    def test_partial_response_metadata_records_partial_status(self):
        meta = self.build_response_meta(partial=True)

        self.assertTrue(meta.partial)

    def test_canonical_enrichment_url_dedupes_tracking_and_anchors(self):
        variants = [
            canonicalize_enrichment_url("HTTPS://Example.edu/fees"),
            canonicalize_enrichment_url("https://example.edu/fees/"),
            canonicalize_enrichment_url("https://example.edu/fees?utm_source=x"),
            canonicalize_enrichment_url("https://example.edu/fees#undergraduate"),
        ]
        self.assertEqual(
            {item.canonicalUrlWithoutHash for item in variants},
            {"https://example.edu/fees"},
        )
        self.assertEqual(variants[-1].hash, "undergraduate")
        meaningful = canonicalize_enrichment_url(
            "https://example.edu/fees?level=undergraduate"
        )
        self.assertNotEqual(
            meaningful.canonicalUrlWithoutHash,
            variants[0].canonicalUrlWithoutHash,
        )
        self.assertIn("level", meaningful.queryParamsPreserved)
        self.assertEqual(
            canonicalize_enrichment_url("/fees/?utm_campaign=x#postgraduate")
            .canonicalUrlWithoutHash,
            "/fees",
        )

    def test_cross_programme_plan_groups_shared_page_once(self):
        inputs = []
        for index in range(10):
            inputs.append({
                "programmeKey": f"programme-{index}",
                "programmeUrl": f"https://example.edu/courses/subject-{index}",
                "targetFields": ["fees"],
                "links": [{
                    "text": "Tuition fees",
                    "href": (
                        "https://example.edu/fees"
                        if index % 2 == 0
                        else f"https://example.edu/fees/?utm_source=test#{index}"
                    ),
                }],
            })
        plan = build_cross_programme_enrichment_plan(
            inputs,
            max_links_per_programme=2,
        )
        self.assertEqual(plan["uniquePagesDiscovered"], 1)
        self.assertEqual(plan["duplicateFetchesAvoided"], 9)
        page = next(iter(plan["pages"].values()))
        self.assertEqual(len(page["linkedByProgrammes"]), 10)
        self.assertEqual(len(page["anchorsSeen"]), 5)

    def test_request_controls_default_to_uncapped_detail_runs(self):
        extract_request = ExtractRequest(url="https://example.edu")
        crawl_request = CrawlRequest(url="https://example.edu")

        self.assertFalse(extract_request.extract_details)
        self.assertFalse(crawl_request.extract_details)
        self.assertIsNone(extract_request.password)
        self.assertIsNone(crawl_request.password)
        self.assertIsNone(extract_request.max_detail_pages)
        self.assertIsNone(crawl_request.max_detail_pages)
        self.assertTrue(extract_request.enrich_detail_fields)
        self.assertEqual(extract_request.max_field_enrichment_links_per_programme, 2)
        self.assertEqual(extract_request.max_total_field_enrichment_pages, 10)
        self.assertEqual(extract_request.max_field_enrichment_chars_per_page, 12000)
        self.assertEqual(
            extract_request.max_field_enrichment_runtime_ms_per_programme,
            10000,
        )
        self.assertTrue(extract_request.expand_detail_accordions)
        self.assertTrue(extract_request.expand_enrichment_accordions)
        self.assertTrue(extract_request.use_scoped_enrichment_cache)

        self.assertIsNone(
            ExtractRequest(
                url="https://example.edu",
                max_detail_pages=None,
            ).max_detail_pages
        )
        self.assertEqual(
            CrawlRequest(
                url="https://example.edu",
                max_detail_pages=0,
            ).max_detail_pages,
            0,
        )
        self.assertEqual(
            CrawlRequest(
                url="https://example.edu",
                max_detail_pages=103,
            ).max_detail_pages,
            103,
        )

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

    def test_generic_candidate_eligibility_gate(self):
        generic_cases = [
            ("Online courses", "https://example.edu/courses/online"),
            ("Degree Shows 2026", "https://example.edu/degree-shows/2026"),
            ("Live Q&A", "https://example.edu/events/live-qa"),
            ("Exchange programme", "https://example.edu/campuses/exchange-programme"),
        ]
        for title, url in generic_cases:
            result = main.is_depth_one_eligible(detail_candidate(title, url))
            self.assertFalse(result.eligible, title)
            self.assertTrue(result.skipReason)

        for title, url in [
            ("Tuition fees", "https://example.edu/courses/fees"),
            ("Entry requirements", "https://example.edu/courses/entry-requirements"),
            ("English language requirements", "https://example.edu/courses/english-requirements"),
        ]:
            result = main.is_depth_one_eligible(detail_candidate(title, url))
            self.assertFalse(result.eligible, title)
            self.assertIn("field enrichment source", result.skipReason)

    def test_ranking_prefers_api_and_real_award_titles(self):
        generic = detail_candidate(
            "Online courses",
            "https://example.edu/courses/online",
        )
        foundation = detail_candidate(
            "Integrated Foundation Year BA/BSc(Hons)",
            "https://example.edu/courses/integrated-foundation-year",
        )
        architecture = detail_candidate(
            "Architecture BA(Hons)",
            "https://example.edu/courses/architecture-ba",
        )
        api = CrawlProgrammeCandidate(
            name="Illustration BA(Hons)",
            url="https://example.edu/courses/illustration-ba",
            confidence=90,
            source="api",
            candidateKind="programme_record_api",
            routeKind="api_programme_record",
            urlKind="direct",
        )
        selected, tasks = main.build_detail_extraction_tasks(
            [generic, foundation, architecture, api],
            max_detail_pages=3,
            extraction_mode="catalog",
        )

        self.assertEqual(selected[0][0].name, "Illustration BA(Hons)")
        selected_names = [candidate.name for candidate, _task in selected]
        self.assertIn("Integrated Foundation Year BA/BSc(Hons)", selected_names)
        self.assertIn("Architecture BA(Hons)", selected_names)
        generic_task = next(task for task in tasks if task.candidateName == "Online courses")
        self.assertFalse(generic_task.selected)

    def test_title_url_mismatch_is_reviewed_and_deferred(self):
        mismatch = detail_candidate(
            "Business Management Bachelor",
            "https://example.edu/courses/master-business-management",
        )
        clean = detail_candidate(
            "Architecture BA(Hons)",
            "https://example.edu/courses/architecture-ba",
        )
        mismatch_result = main.is_depth_one_eligible(mismatch)
        self.assertTrue(mismatch_result.eligible)
        self.assertTrue(mismatch_result.needsReview)
        self.assertIn("title_url_mismatch", mismatch_result.qualityFlags)

        selected, tasks = main.build_detail_extraction_tasks(
            [mismatch, clean],
            max_detail_pages=1,
            extraction_mode="catalog",
        )
        self.assertEqual(selected[0][0].name, "Architecture BA(Hons)")
        mismatch_task = next(
            task for task in tasks
            if task.candidateName == "Business Management Bachelor"
        )
        self.assertFalse(mismatch_task.selected)
        self.assertIn("cap", mismatch_task.skipReason)

    def test_detail_title_can_replace_mismatched_listing_title(self):
        candidate = detail_candidate(
            "Business Management Bachelor",
            "https://example.edu/courses/master-data-science",
        )
        self.assertTrue(
            main.detail_title_should_replace_candidate(
                candidate,
                "Data Science MSc",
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
        self.assertEqual(merged.fees, "GBP 18,000")

    def test_catalog_fee_cleaning_keeps_only_currency_amounts(self):
        self.assertEqual(
            main.clean_catalog_fee_values(
                "June Fees: UK/EU citizens – £9,535 per annum | "
                "October Fees: UK/EU citizens £9,790 per annum"
            ),
            "£9,535 / £9,790",
        )
        self.assertEqual(
            main.clean_catalog_fee_values(
                "UK £12,744 (Full Time), £6,372 (Part Time) "
                "International £24,952 (Full Time), £12,476 (Part Time)"
            ),
            "£12,744 / £6,372 / £24,952 / £12,476",
        )
        self.assertEqual(
            main.clean_catalog_fee_values(
                "Local RM 62,820 International RM 73,935"
            ),
            "RM 62,820 / RM 73,935",
        )

    def test_unlabelled_department_and_faculty_are_removed(self):
        programmes, rejected = main.enforce_explicit_academic_units(
            [
                ExtractedProgram(
                    name="Business Management BA",
                    department="Business",
                    faculty="Creative Arts",
                )
            ],
            "# Business Management BA\n\nBuild practical management skills.",
        )
        self.assertEqual(programmes[0].department, "")
        self.assertEqual(programmes[0].faculty, "")
        self.assertEqual(rejected, 2)

    def test_explicit_academic_unit_evidence_is_preserved(self):
        programmes, rejected = main.enforce_explicit_academic_units(
            [
                ExtractedProgram(
                    name="Business Management BA",
                    department="Business",
                    faculty="Arts and Humanities",
                )
            ],
            "School of Business | Faculty: Arts and Humanities",
        )
        self.assertEqual(programmes[0].department, "Business")
        self.assertEqual(programmes[0].faculty, "Arts and Humanities")
        self.assertEqual(rejected, 0)

    def test_catalog_merge_preserves_foundation_level_and_url(self):
        source_url = "https://example.edu/courses/foundation-art"
        merged = main.merge_catalog_row(
            CatalogCourseRow(
                courseName="Foundation Art and Design",
                courseUrl=source_url,
                levelOfStudy="Foundation",
                location="London",
            ),
            CatalogCourseRow(
                courseName="Foundation Art and Design",
                courseUrl="",
                levelOfStudy="Other",
                location="",
            ),
            source_url=source_url,
        )
        self.assertEqual(merged.levelOfStudy, "Foundation")
        self.assertEqual(merged.courseUrl, source_url)
        self.assertEqual(merged.location, "London")
        self.assertTrue(
            main.is_generic_detail_result(
                CatalogCourseRow(courseName="Online courses"),
                "https://example.edu/courses/online",
            )
        )

    def test_ucas_entry_field_is_single_and_separate_from_credits(self):
        text = "Entry requirements: 96-112 UCAS points. The programme has 180 ECTS."
        self.assertEqual(
            main.extract_ucas_entry_requirement_from_text(text),
            "96-112 UCAS points",
        )
        fields = CatalogCourseRow.model_fields
        self.assertIn("ucasEntryRequirements", fields)
        self.assertNotIn("ucasTariff", fields)
        row = CatalogCourseRow(
            credits="180",
            creditsUnit="ECTS",
            ucasEntryRequirements="96-112 UCAS points",
        )
        self.assertEqual(row.credits, "180")
        self.assertEqual(row.ucasEntryRequirements, "96-112 UCAS points")

    def test_max_detail_pages_five_is_respected(self):
        candidates = [
            detail_candidate(
                f"Subject {index} BSc",
                f"https://example.edu/courses/subject-{index}-bsc",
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

    def test_uncapped_detail_selection_plans_all_eligible_candidates(self):
        candidates = [
            detail_candidate(
                f"Subject {index} BSc",
                f"https://example.edu/courses/subject-{index}-bsc",
            )
            for index in range(103)
        ]
        selected, tasks = main.build_detail_extraction_tasks(
            candidates,
            max_detail_pages=None,
            extraction_mode="catalog",
        )

        self.assertEqual(len(selected), 103)
        self.assertEqual(sum(task.selected for task in tasks), 103)
        self.assertFalse(
            any("max_detail_pages cap" in task.skipReason for task in tasks)
        )

    def test_zero_detail_cap_is_reported_as_uncapped(self):
        request = CrawlRequest(
            url="https://example.edu/courses",
            extract_details=True,
            max_detail_pages=0,
        )
        self.assertEqual(request.max_detail_pages, 0)
        self.assertNotIn(
            "Full production depth-1 extraction is not implemented yet",
            inspect.getsource(main.crawl),
        )
        self.assertNotIn(
            "debug - no model call",
            inspect.getsource(main.extract),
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

    def test_detail_compaction_meaningfully_reduces_boilerplate(self):
        valuable = """
        # Architecture BA(Hons)
        ## Key facts
        Duration: 3 years full-time
        Location: Falmouth Campus
        ## Fees
        International tuition fee: GBP 19,950 per year
        ## Entry requirements
        96-112 UCAS points
        ## English language requirements
        IELTS 6.0 overall
        """
        noise = "\n\n".join(
            f"## Open day event {index}\nStudent life accommodation newsletter "
            "privacy policy follow us social media apply now."
            for index in range(180)
        )
        compacted, diagnostics = compact_detail_markdown_for_extraction(
            valuable + noise,
            max_chars=12000,
        )
        self.assertLess(len(compacted), len(valuable + noise) * 0.6)
        for expected in [
            "Architecture BA(Hons)",
            "Duration",
            "International tuition",
            "UCAS points",
            "IELTS",
        ]:
            self.assertIn(expected, compacted)
        self.assertGreater(diagnostics["prefilterDroppedSections"], 0)

    def test_audit_description_preserves_explicit_overview_verbatim(self):
        markdown = """
        # University program data

        Source: https://example.edu/courses/architecture

        # Primary rendered page content

        ## Architecture BA(Hons)

        ### Course overview

        Design buildings that respond to people, place and climate.

        You will explore materials, spatial practice and sustainable construction.

        - Work in dedicated studios
        - Develop a professional portfolio

        ### Modules

        Year 1: Design Studio, History, Technology.

        ### Entry requirements

        112 UCAS points.
        """
        compacted, diagnostics = compact_detail_markdown_for_extraction(
            markdown,
            max_chars=5000,
            preserve_description=True,
        )

        self.assertIn(VERBATIM_DESCRIPTION_BEGIN, compacted)
        self.assertTrue(diagnostics["descriptionSectionDetected"])
        self.assertEqual(diagnostics["descriptionSectionHeading"], "Course overview")
        self.assertTrue(diagnostics["descriptionPreserved"])
        self.assertFalse(diagnostics["descriptionFallbackUsed"])

        description = extract_preserved_description_html(compacted)
        self.assertEqual(
            description,
            "<p>Design buildings that respond to people, place and climate.</p>\n"
            "<p>You will explore materials, spatial practice and sustainable construction.</p>\n"
            "<ul><li>Work in dedicated studios</li>"
            "<li>Develop a professional portfolio</li></ul>",
        )
        self.assertNotIn("Design Studio, History, Technology", description)
        self.assertNotIn("112 UCAS points", description)

    def test_audit_description_uses_first_course_specific_intro_as_fallback(self):
        markdown = """
        # University program data

        Source: https://example.edu/courses/data-science

        # Primary rendered page content

        ## Data Science MSc

        This course combines statistical reasoning, machine learning and applied computing.

        You will learn to build responsible data products for real organisations.

        ### Modules

        Machine Learning, Data Engineering, Dissertation.
        """
        compacted, diagnostics = compact_detail_markdown_for_extraction(
            markdown,
            max_chars=4000,
            preserve_description=True,
        )

        self.assertTrue(diagnostics["descriptionSectionDetected"])
        self.assertTrue(diagnostics["descriptionFallbackUsed"])
        self.assertEqual(diagnostics["descriptionSectionHeading"], "Data Science MSc")
        self.assertEqual(
            extract_preserved_description_html(compacted),
            "<p>This course combines statistical reasoning, machine learning and applied computing.</p>\n"
            "<p>You will learn to build responsible data products for real organisations.</p>",
        )

    def test_description_prefers_overview_over_accreditation_notice(self):
        markdown = """
        # Architecture BA(Hons)

        ## Accreditation

        This course is prescribed by a professional regulator and remains subject to review.

        ## Course overview

        This course explores architecture through design studios, material investigation and public practice.

        You will develop an independent approach to place, climate and construction.

        ## Modules

        Studio, Technology, Dissertation.
        """
        compacted, diagnostics = compact_detail_markdown_for_extraction(
            markdown,
            max_chars=5000,
            preserve_description=True,
        )
        description = extract_preserved_description_html(compacted)
        self.assertIn("This course explores architecture", description)
        self.assertNotIn("professional regulator", description)
        self.assertEqual(diagnostics["descriptionSectionHeading"], "Course overview")
        self.assertIn("preferred explicit overview", diagnostics["descriptionSelectedReason"])

    def test_safe_title_cleanup_preserves_complete_parentheticals(self):
        dangling_examples = [
            ("Certificate in Higher Education (", "Certificate in Higher Education"),
            (
                "Integrated Master's Combined Arts MA (",
                "Integrated Master's Combined Arts MA",
            ),
            ("Illustration BA(Hons) (", "Illustration BA(Hons)"),
            ("Illustration MA (", "Illustration MA"),
        ]
        for raw, expected in dangling_examples:
            self.assertEqual(clean_programme_title(raw)[0], expected)
        self.assertEqual(
            clean_programme_title("Illustration BA(Hons)")[0],
            "Illustration BA(Hons)",
        )
        self.assertEqual(
            clean_programme_title("Illustration BA(Hons) (Online)")[0],
            "Illustration BA(Hons) (Online)",
        )

    def test_event_and_category_routes_are_rejected_before_detail_selection(self):
        for title, url in [
            ("Data Science Live Q&A", "https://example.edu/events/data-science-live-qa"),
            ("Degree Shows 2026", "https://example.edu/degree-shows/2026"),
            ("Online courses", "https://example.edu/courses/online"),
        ]:
            candidate_kind, route_kind, reasons = main.classify_route_kind(
                title,
                url,
            )
            self.assertEqual(candidate_kind, "reject")
            self.assertEqual(route_kind, "unknown")
            self.assertTrue(reasons)

        specific_online_award = detail_candidate(
            "Data Science BSc (Online)",
            "https://example.edu/courses/online/data-science-bsc",
        )
        self.assertTrue(main.is_depth_one_eligible(specific_online_award).eligible)

    def test_healthy_seed_count_includes_strong_api_programme_records(self):
        candidates = [
            CrawlProgrammeCandidate(
                name=f"Business Management MSc {index}",
                url=f"https://example.edu/programmes/business-management-{index}",
                confidence=90,
                source="api",
                candidateKind="programme_record_api",
                routeKind="api_programme_record",
            )
            for index in range(6)
        ]
        self.assertEqual(
            main.count_healthy_seed_programme_candidates(candidates),
            6,
        )

    def test_enrichment_chunking_keeps_relevant_sections_after_old_80k_boundary(self):
        long_intro = "General policy information. " * 4000
        markdown = (
            "# General information\n\n"
            f"{long_intro}\n\n"
            "# English language requirements\n\n"
            "All postgraduate programmes require IELTS 6.5 overall."
        )
        snippets = split_enrichment_snippets(markdown, max_chars=4000)
        combined = "\n".join(item["text"] for item in snippets)
        self.assertGreater(len(markdown), 80_000)
        self.assertIn("IELTS 6.5 overall", combined)
        self.assertGreater(len(snippets), 1)

    def test_seed_level_ranking_preference_is_not_hard_rejection(self):
        undergraduate = detail_candidate(
            "Architecture BA(Hons)",
            "https://example.edu/study/undergraduate/architecture",
        )
        postgraduate = detail_candidate(
            "Architecture MSc",
            "https://example.edu/study/postgraduate/architecture",
        )
        selected, tasks = main.build_detail_extraction_tasks(
            [postgraduate, undergraduate],
            max_detail_pages=1,
            extraction_mode="catalog",
            seed_url="https://example.edu/study/undergraduate",
        )
        self.assertEqual(selected[0][0].name, "Architecture BA(Hons)")
        postgraduate_task = next(
            task for task in tasks if task.candidateName == "Architecture MSc"
        )
        self.assertIn("downranked", postgraduate_task.seedLevelPreference)
        self.assertNotIn(
            "generic/category",
            postgraduate_task.skipReason,
        )

    def test_plural_courses_category_is_rejected(self):
        category = detail_candidate(
            "Expert Postgraduate Courses and Specialist Postgraduate Courses",
            "https://example.edu/en/courses/expert-specialist-postgraduate-courses/",
        )
        result = main.is_depth_one_eligible(category)
        self.assertFalse(result.eligible)
        self.assertIn("generic", result.skipReason)

    def test_audit_parser_replaces_model_summary_with_preserved_source_text(self):
        markdown = f"""
        ## Preserved Programme Overview / Description

        {VERBATIM_DESCRIPTION_BEGIN}

        The programme develops critical approaches to visual communication.

        - Test ideas through live briefs
        - Build an independent practice

        <!-- END VERBATIM PROGRAMME DESCRIPTION -->
        """
        programmes = [
            ExtractedProgram(
                name="Graphic Design BA(Hons)",
                description="<p>A concise course about becoming a graphic designer.</p>",
            )
        ]
        enforced, rejected = enforce_verbatim_programme_descriptions(
            programmes,
            markdown,
            page_type="detail",
        )

        self.assertEqual(rejected, 0)
        self.assertEqual(
            enforced[0].description,
            "<p>The programme develops critical approaches to visual communication.</p>\n"
            "<ul><li>Test ideas through live briefs</li>"
            "<li>Build an independent practice</li></ul>",
        )

    def test_audit_parser_blanks_non_verbatim_listing_description(self):
        programmes = [
            ExtractedProgram(
                name="History BA",
                description="<p>A rewritten summary of the course.</p>",
            )
        ]
        enforced, rejected = enforce_verbatim_programme_descriptions(
            programmes,
            "History BA explores archives and public memory.",
            page_type="listing",
        )
        self.assertEqual(enforced[0].description, "")
        self.assertEqual(rejected, 1)

    def test_audit_parser_leaves_description_blank_when_detail_has_no_source_block(self):
        programmes = [
            ExtractedProgram(
                name="History BA",
                description="<p>Model-written prose that was not selected from the page.</p>",
            )
        ]
        enforced, rejected = enforce_verbatim_programme_descriptions(
            programmes,
            "# History BA\n\n## Fees\n\nGBP 9,250 per year.",
            page_type="detail",
        )
        self.assertEqual(enforced[0].description, "")
        self.assertEqual(rejected, 1)

    def test_audit_prompt_requires_verbatim_description_extraction(self):
        prompt = main.build_extraction_system_prompt("https://example.edu/course")
        description_start = prompt.index(
            '"description"\nExtract the official programme-specific description'
        )
        description_rules = prompt[
            description_start:prompt.index('"intake_dates"', description_start)
        ].lower()
        self.assertIn("extract the official programme-specific description verbatim", description_rules)
        self.assertIn("do not summarize", description_rules)
        self.assertIn('use ""', description_rules)

    def test_enrichment_page_classification(self):
        self.assertEqual(
            classify_field_enrichment_page_type(
                "Tuition fees for international students",
                "https://example.edu/study/fees",
            ),
            "fees_page",
        )
        self.assertEqual(
            classify_field_enrichment_page_type(
                "Academic entry requirements and UCAS points",
                "https://example.edu/admissions/entry-requirements",
            ),
            "entry_requirements_page",
        )
        self.assertEqual(
            classify_field_enrichment_page_type(
                "English language requirements IELTS TOEFL",
                "https://example.edu/international/english-requirements",
            ),
            "english_requirements_page",
        )
        candidate_kind, route_kind, _reasons = main.classify_route_kind(
            "English language requirements",
            "https://example.edu/international/english-requirements",
        )
        self.assertNotIn(
            candidate_kind,
            {"programme_detail", "programme_record_api"},
        )

    def test_scored_enrichment_classifier_accepts_field_pages_and_rejects_fluff(self):
        positive_cases = [
            ("Fees and funding", "https://example.edu/study/fees", "fees_page"),
            (
                "International entry requirements",
                "https://example.edu/international/entry-requirements",
                "international_entry_requirements_page",
            ),
            (
                "English language requirements",
                "https://example.edu/admissions/english-language",
                "english_requirements_page",
            ),
            (
                "Scholarships and bursaries",
                "https://example.edu/study/scholarships",
                "funding_page",
            ),
        ]
        for title, url, expected_type in positive_cases:
            result = classify_enrichment_candidate(text=title, url=url)
            self.assertTrue(result["accepted"], title)
            self.assertEqual(result["enrichmentCandidateType"], expected_type)
            self.assertGreater(result["enrichmentConfidence"], 0)

        for title, url in [
            ("Accommodation", "https://example.edu/student-life/accommodation"),
            ("Campus life", "https://example.edu/campus-life"),
            ("Open day", "https://example.edu/events/open-day"),
            ("Latest news", "https://example.edu/news/latest"),
        ]:
            result = classify_enrichment_candidate(text=title, url=url)
            self.assertFalse(result["accepted"], title)
            self.assertTrue(result["enrichmentRejectReason"])

    def test_enrichment_classifier_scans_late_full_page_sections(self):
        result = classify_enrichment_candidate(
            text="International information",
            url="https://example.edu/international/information",
            page_text=(
                ("General information for applicants. " * 5000)
                + " English language requirements IELTS 6.5 TOEFL 90 PTE 62."
            ),
            headings=["English language requirements"],
        )
        self.assertTrue(result["accepted"])
        self.assertEqual(
            result["enrichmentCandidateType"],
            "english_requirements_page",
        )

    def test_enrichment_plan_reports_candidate_acceptance_and_rejection(self):
        plan = build_cross_programme_enrichment_plan([{
            "programmeKey": "architecture",
            "programmeName": "Architecture BA(Hons)",
            "programmeUrl": "https://example.edu/courses/architecture-ba",
            "targetFields": ["fees"],
            "links": [
                {
                    "text": "Tuition fees",
                    "href": "https://example.edu/study/tuition-fees",
                },
                {
                    "text": "Accommodation",
                    "href": "https://example.edu/student-life/accommodation",
                },
            ],
            "programmeContext": {},
        }])
        self.assertEqual(plan["enrichmentCandidatesFound"], 2)
        self.assertEqual(plan["enrichmentCandidatesAccepted"], 1)
        self.assertEqual(plan["enrichmentCandidatesRejected"], 1)
        page = next(iter(plan["pages"].values()))
        self.assertEqual(page["enrichmentCandidateType"], "fees_page")
        self.assertGreater(page["enrichmentConfidence"], 0)
        self.assertTrue(page["enrichmentSelectionReasons"])

    def test_non_award_short_course_rejection_and_award_safe_levels(self):
        title = "From Beginner to Master: After Effects"
        url = (
            "https://example.edu/study/short-courses/"
            "digital-skills-short-courses/beginner-master-after-effects"
        )
        rejected, reasons = main.classify_non_award_short_course(title, url)
        self.assertTrue(rejected)
        self.assertTrue(reasons)
        eligibility = main.is_depth_one_eligible(detail_candidate(title, url))
        self.assertFalse(eligibility.eligible)
        self.assertIn("non-award short course", eligibility.skipReason)
        self.assertIn("non_award_short_course", eligibility.qualityFlags)
        selected, _tasks = main.build_detail_extraction_tasks(
            [detail_candidate(title, url)],
            max_detail_pages=1,
            extraction_mode="catalog",
            allow_non_award_short_courses=True,
        )
        self.assertEqual(len(selected), 1)
        self.assertNotEqual(main.normalise_level(title), "Master's")
        self.assertEqual(
            main.normalize_catalog_level_of_study("", title),
            "Other",
        )

        self.assertEqual(
            main.normalise_level("Master of Business Administration MBA"),
            "Master's",
        )
        self.assertEqual(
            main.normalise_level("MSc Business Analytics and Consultancy"),
            "Master's",
        )
        self.assertEqual(
            main.normalise_level(
                "Postgraduate Certificate in Higher Education"
            ),
            "Certificate / Diploma",
        )
        self.assertEqual(
            main.normalize_catalog_level_of_study(
                "",
                "Postgraduate Certificate in Higher Education",
            ),
            "Other",
        )

    def test_rejected_candidate_has_frontend_safe_confidence_semantics(self):
        short_course = detail_candidate(
            "From Beginner to Master: After Effects",
            "https://example.edu/study/short-courses/"
            "digital-skills-short-courses/beginner-master-after-effects",
            confidence=95,
        )
        valid_msc = detail_candidate(
            "MSc Business Analytics and Consultancy",
            "https://example.edu/courses/msc-business-analytics",
            confidence=92,
        )
        valid_mba = detail_candidate(
            "MBA Master of Business Administration",
            "https://example.edu/courses/mba-business-administration",
            confidence=90,
        )
        _selected, tasks = main.build_detail_extraction_tasks(
            [short_course, valid_msc, valid_mba],
            max_detail_pages=3,
            extraction_mode="catalog",
        )
        main.apply_candidate_frontend_semantics(
            [short_course, valid_msc, valid_mba],
            tasks,
        )

        self.assertTrue(short_course.rejected)
        self.assertFalse(short_course.finalCandidateEligible)
        self.assertFalse(short_course.selectedForDetailExtraction)
        self.assertEqual(
            short_course.rejectionCategory,
            "non_award_short_course",
        )
        self.assertTrue(short_course.rejectionReason)
        self.assertEqual(short_course.discoveryConfidence, 95)
        self.assertEqual(short_course.programmeConfidence, 0)
        self.assertEqual(short_course.confidence, 0)
        self.assertGreaterEqual(short_course.rejectionConfidence, 95)

        for candidate in [valid_msc, valid_mba]:
            self.assertFalse(candidate.rejected)
            self.assertTrue(candidate.finalCandidateEligible)
            self.assertTrue(candidate.selectedForDetailExtraction)
            self.assertGreater(candidate.programmeConfidence, 0)
            self.assertEqual(candidate.level or main.normalise_level(candidate.name), "Master's")

    def test_frontend_diagnostics_complete_and_partial_statuses(self):
        candidates = [
            detail_candidate(
                "Architecture BA(Hons)",
                "https://example.edu/courses/architecture-ba",
            ),
            detail_candidate(
                "Illustration BA(Hons)",
                "https://example.edu/courses/illustration-ba",
            ),
        ]
        tasks = [
            main.CrawlDetailExtractionDiagnostic(
                candidateName=candidate.name,
                candidateUrl=candidate.url,
                resolvedUrl=candidate.url,
                selected=True,
                status="succeeded",
            )
            for candidate in candidates
        ]
        main.apply_candidate_frontend_semantics(candidates, tasks)
        diagnostics = main.CrawlDiagnostics(
            detailExtractionEnabled=True,
            detailPagesPlanned=2,
            detailPagesAttempted=2,
            detailPagesSucceeded=2,
            detailPagesFailed=0,
            detailPagesSkipped=0,
            detailCompletionStatus="complete",
            depthOneReady=True,
            baseRowsCreated=2,
            finalRowsReturned=2,
            rowPreservationStatus="complete",
        )
        summary = main.build_frontend_diagnostics(
            extract_details=True,
            candidates=candidates,
            diagnostics=diagnostics,
            final_output_count=2,
            warnings=["Fixture warning"],
        )
        self.assertEqual(summary.depthOneStatus, "complete")
        self.assertEqual(summary.detailsAttempted, 2)
        self.assertEqual(summary.detailsSucceeded, 2)
        self.assertEqual(summary.detailsFailed, 0)
        self.assertEqual(summary.finalCandidateCount, 2)
        self.assertTrue(summary.depthOneReady)

        diagnostics.detailPagesSucceeded = 1
        diagnostics.detailPagesFailed = 1
        diagnostics.baseFallbackRowsUsed = 1
        partial_summary = main.build_frontend_diagnostics(
            extract_details=True,
            candidates=candidates,
            diagnostics=diagnostics,
            final_output_count=2,
            warnings=[],
        )
        self.assertEqual(
            partial_summary.depthOneStatus,
            "complete_with_fallbacks",
        )
        self.assertFalse(partial_summary.partial)
        self.assertTrue(partial_summary.depthOneReady)
        self.assertEqual(partial_summary.baseFallbackRowsUsed, 1)

    def test_frontend_diagnostics_skips_when_no_eligible_candidates(self):
        short_course = detail_candidate(
            "From Beginner to Master: Photoshop",
            "https://example.edu/study/short-courses/beginner-master-photoshop",
        )
        main.apply_candidate_frontend_semantics([short_course], [])
        diagnostics = main.CrawlDiagnostics(
            detailExtractionEnabled=True,
            nonAwardShortCourseRejectedCount=1,
        )
        summary = main.build_frontend_diagnostics(
            extract_details=True,
            candidates=[short_course],
            diagnostics=diagnostics,
            final_output_count=0,
            warnings=[],
        )
        self.assertEqual(summary.depthOneStatus, "skipped")
        self.assertEqual(summary.shortCoursesRejected, 1)
        self.assertEqual(summary.finalCandidateCount, 0)

    def test_frontend_diagnostics_depth_one_off_reports_normal_extraction(self):
        diagnostics = main.CrawlDiagnostics(
            extractDetailsRequested=False,
            normalExtractionAttempted=True,
            normalExtractionSucceeded=True,
            normalExtractionReturnedRows=2,
            candidateFallbackRowsCreated=0,
            candidateDiscoveryAttempted=True,
            candidateDiscoveryOnly=False,
            detailExtractionAttempted=False,
            finalOutputSource="seed_listing_model_extraction",
        )
        summary = main.build_frontend_diagnostics(
            extract_details=False,
            candidates=[],
            diagnostics=diagnostics,
            final_output_count=2,
            warnings=[],
        )

        self.assertEqual(summary.depthOneStatus, "not_requested")
        self.assertTrue(summary.normalExtractionAttempted)
        self.assertTrue(summary.normalExtractionSucceeded)
        self.assertEqual(summary.normalExtractionReturnedRows, 2)
        self.assertEqual(summary.candidateFallbackRowsCreated, 0)
        self.assertFalse(summary.detailExtractionAttempted)
        self.assertFalse(summary.candidateDiscoveryOnly)
        self.assertEqual(
            summary.finalOutputSource,
            "seed_listing_model_extraction",
        )

    def test_crawl_response_serializes_frontend_depth_one_contract(self):
        summary = main.CrawlFrontendDiagnostics(
            candidateCount=3,
            finalCandidateCount=2,
            detailRunMode="uncapped",
            requestMaxRuntimeMs=None,
            requestMaxDetailRuntimeMs=45000,
            detailsPlanned=2,
            detailsAttempted=2,
            detailsSucceeded=2,
            shortCoursesRejected=1,
            enrichmentEnabled=False,
            enrichmentSkipped=True,
            enrichmentSkippedReason=(
                "temporarily_disabled_for_depth_one_stabilization"
            ),
            enrichmentPagesPlanned=0,
            enrichmentPagesRendered=0,
            enrichmentPagesParsed=0,
            depthOneStatus="complete",
            depthOneStatusReason="All planned detail pages produced final records.",
            depthOneReady=True,
        )
        response = main.CrawlResponse(
            depthOneStatus=summary.depthOneStatus,
            depthOneStatusReason=summary.depthOneStatusReason,
            depthOneReady=summary.depthOneReady,
            frontendDiagnostics=summary,
        )
        payload = response.model_dump()

        self.assertEqual(payload["depthOneStatus"], "complete")
        self.assertTrue(payload["depthOneReady"])
        self.assertEqual(
            payload["frontendDiagnostics"]["shortCoursesRejected"],
            1,
        )
        self.assertEqual(
            payload["frontendDiagnostics"]["detailsSucceeded"],
            2,
        )
        self.assertFalse(
            payload["frontendDiagnostics"]["enrichmentEnabled"]
        )
        self.assertTrue(
            payload["frontendDiagnostics"]["enrichmentSkipped"]
        )
        self.assertEqual(
            payload["frontendDiagnostics"]["enrichmentPagesRendered"],
            0,
        )
        self.assertEqual(
            payload["frontendDiagnostics"]["requestMaxDetailRuntimeMs"],
            45000,
        )

    def test_description_selection_downranks_regulatory_notice_and_cta(self):
        markdown = """
        # Architecture BA(Hons)

        ## Overview

        This course is currently prescribed by a professional regulator and is
        subject to change. From 31 December, find out more by getting in touch
        with our course advisors.

        ## Course details

        This course develops an independent architectural practice through
        design studios, material investigation and live public projects. You
        will explore climate, construction, history and professional practice.
        """
        result = main.detect_programme_description_section(markdown)
        self.assertEqual(result["descriptionSectionHeading"], "Course details")
        self.assertIn("architectural practice", result["body"])
        self.assertTrue(result["descriptionDownrankedReasons"])

    def test_runtime_diagnostics_distinguish_reached_after_completion(self):
        runtime = main.CrawlRuntimeBudget(
            max_runtime_ms=1,
            soft_timeout_buffer_ms=1,
            max_discovery_runtime_ms=1,
            max_detail_runtime_ms=1000,
        )
        runtime.started_at -= 10
        diagnostics = main.CrawlDiagnostics(
            detailCompletionStatus="complete",
            detailPagesPlanned=2,
            detailPagesAttempted=2,
            detailPagesSucceeded=2,
            partialResponse=False,
        )
        main.update_runtime_diagnostics(diagnostics, runtime)
        self.assertTrue(diagnostics.runtimeLimitReached)
        self.assertFalse(diagnostics.runtimeStoppedExecution)
        self.assertTrue(diagnostics.runtimeReachedAfterCompletion)
        self.assertFalse(diagnostics.completionWasAffectedByRuntime)

        diagnostics.partialResponse = True
        diagnostics.partialReason = "Runtime timeout stopped detail extraction."
        diagnostics.stoppedStage = "detail_extraction"
        diagnostics.detailCompletionStatus = "partial"
        diagnostics.detailPagesAttempted = 1
        diagnostics.detailPagesSucceeded = 1
        main.update_runtime_diagnostics(diagnostics, runtime)
        self.assertTrue(diagnostics.runtimeStoppedExecution)
        self.assertTrue(diagnostics.completionWasAffectedByRuntime)
        self.assertTrue(diagnostics.runtimeStopReason)

    def test_scoped_enrichment_level_and_subject_matching(self):
        undergraduate_context = build_programme_scope_context(
            candidate_name="Computer Science BSc",
            detail_name="Computer Science BSc",
            url="https://example.edu/courses/computer-science-bsc",
            level="Bachelors",
        )
        postgraduate_rule = ScopedEnrichmentRule(
            fieldName="entry_ielts",
            value="IELTS 6.5 overall",
            confidence=4,
            scope={"level": "postgraduate", "appliesUnlessOtherwiseStated": True},
        )
        matched, _score, _reason = match_scoped_enrichment_rule(
            postgraduate_rule,
            undergraduate_context,
        )
        self.assertFalse(matched)

        rules = extract_scoped_rules_from_snippets(
            [
                {"text": "Computer Science UCAS 96 points."},
                {"text": "Engineering UCAS 104 points."},
                {"text": "All undergraduate courses require IELTS 6.0 overall unless otherwise stated."},
            ],
            source_url="https://example.edu/entry",
            source_page_type="entry_requirements_page",
        )
        computer_rule = next(
            rule for rule in rules
            if rule.fieldName == "ucasEntryRequirements"
            and "96" in rule.value
        )
        engineering_rule = next(
            rule for rule in rules
            if rule.fieldName == "ucasEntryRequirements"
            and "104" in rule.value
        )
        self.assertTrue(
            match_scoped_enrichment_rule(
                computer_rule,
                undergraduate_context,
            )[0]
        )
        self.assertFalse(
            match_scoped_enrichment_rule(
                engineering_rule,
                undergraduate_context,
            )[0]
        )
        ambiguous = ScopedEnrichmentRule(
            fieldName="entry_cambridge",
            value="CAE 174",
            confidence=3,
            scope={},
        )
        self.assertFalse(
            match_scoped_enrichment_rule(ambiguous, undergraduate_context)[0]
        )
        universal = ScopedEnrichmentRule(
            fieldName="entry_cambridge",
            value="CAE 169",
            confidence=4,
            scope={},
            isUniversal=True,
        )
        self.assertTrue(
            match_scoped_enrichment_rule(universal, undergraduate_context)[0]
        )

    def test_shared_fee_rules_map_by_level_and_programme_without_cross_contamination(self):
        rules = [
            ScopedEnrichmentRule(
                fieldName="fee_international",
                value="GBP 12,000 per year",
                confidence=4,
                scope={
                    "level": "undergraduate",
                    "feeStatus": "international",
                    "appliesUnlessOtherwiseStated": True,
                },
            ),
            ScopedEnrichmentRule(
                fieldName="fee_international",
                value="GBP 20,000 per year",
                confidence=4,
                scope={
                    "level": "postgraduate",
                    "feeStatus": "international",
                    "appliesUnlessOtherwiseStated": True,
                },
            ),
            ScopedEnrichmentRule(
                fieldName="fee_international",
                value="GBP 15,500 per year",
                confidence=5,
                scope={
                    "programmeName": "Architecture BA(Hons)",
                    "programmeNameTokens": ["architecture"],
                    "level": "undergraduate",
                    "feeStatus": "international",
                },
            ),
        ]

        cases = [
            (
                CatalogCourseRow(
                    courseName="Architecture BA(Hons)",
                    levelOfStudy="Bachelors",
                ),
                build_programme_scope_context(
                    candidate_name="Architecture BA(Hons)",
                    detail_name="Architecture BA(Hons)",
                    url="https://example.edu/courses/architecture-ba",
                    level="Bachelors",
                ),
                "15,500",
            ),
            (
                CatalogCourseRow(
                    courseName="History BA",
                    levelOfStudy="Bachelors",
                ),
                build_programme_scope_context(
                    candidate_name="History BA",
                    detail_name="History BA",
                    url="https://example.edu/courses/history-ba",
                    level="Bachelors",
                ),
                "12,000",
            ),
            (
                CatalogCourseRow(
                    courseName="Data Science MSc",
                    levelOfStudy="Masters",
                ),
                build_programme_scope_context(
                    candidate_name="Data Science MSc",
                    detail_name="Data Science MSc",
                    url="https://example.edu/courses/data-science-msc",
                    level="Masters",
                ),
                "20,000",
            ),
        ]
        for record, context, expected in cases:
            enriched, _sources, _stats = main.apply_scoped_enrichment_rules(
                record,
                rules,
                context,
                "catalog",
            )
            self.assertIn(expected, enriched.fees)

    def test_shared_english_rules_preserve_level_specific_wording(self):
        rules = [
            ScopedEnrichmentRule(
                fieldName="entry_ielts",
                value="IELTS 6.0 overall with no band below 5.5",
                confidence=4,
                scope={
                    "level": "undergraduate",
                    "appliesUnlessOtherwiseStated": True,
                },
            ),
            ScopedEnrichmentRule(
                fieldName="entry_ielts",
                value="IELTS 6.5 overall with no band below 6.0",
                confidence=4,
                scope={
                    "level": "postgraduate",
                    "appliesUnlessOtherwiseStated": True,
                },
            ),
        ]
        cases = [
            (
                ExtractedProgram(name="History BA", level="Bachelor's"),
                build_programme_scope_context(
                    candidate_name="History BA",
                    detail_name="History BA",
                    url="https://example.edu/courses/history-ba",
                    level="Bachelor's",
                ),
                "IELTS 6.0 overall with no band below 5.5",
            ),
            (
                ExtractedProgram(name="History MA", level="Master's"),
                build_programme_scope_context(
                    candidate_name="History MA",
                    detail_name="History MA",
                    url="https://example.edu/courses/history-ma",
                    level="Master's",
                ),
                "IELTS 6.5 overall with no band below 6.0",
            ),
        ]
        for record, context, expected in cases:
            enriched, _sources, _stats = main.apply_scoped_enrichment_rules(
                record,
                rules,
                context,
                "audit",
            )
            self.assertEqual(enriched.entry_ielts, expected)

    def test_fee_scope_does_not_cross_status_or_mode(self):
        context = build_programme_scope_context(
            candidate_name="Architecture BA(Hons)",
            detail_name="Architecture BA(Hons)",
            url="https://example.edu/courses/architecture-ba",
            level="Bachelors",
            location="Falmouth Campus",
            mode="On-campus",
        )
        home_rule = ScopedEnrichmentRule(
            fieldName="fee_international",
            value="GBP 9,250",
            confidence=5,
            scope={
                "programmeName": "Architecture BA(Hons)",
                "programmeNameTokens": ["architecture"],
                "level": "undergraduate",
                "feeStatus": "home",
            },
        )
        online_rule = ScopedEnrichmentRule(
            fieldName="fee_international",
            value="GBP 12,000",
            confidence=5,
            scope={
                "programmeName": "Architecture BA(Hons)",
                "programmeNameTokens": ["architecture"],
                "level": "undergraduate",
                "feeStatus": "international",
                "mode": "online",
            },
        )
        self.assertFalse(match_scoped_enrichment_rule(home_rule, context)[0])
        self.assertFalse(match_scoped_enrichment_rule(online_rule, context)[0])

        matching_rule = ScopedEnrichmentRule(
            fieldName="fee_international",
            value="GBP 19,950 per year",
            confidence=5,
            scope={
                "programmeName": "Architecture BA(Hons)",
                "programmeNameTokens": ["architecture"],
                "level": "undergraduate",
                "feeStatus": "international",
                "mode": "on-campus",
                "campus": "Falmouth Campus",
            },
            sourceUrl="https://example.edu/fees",
            sourcePageType="fees_page",
        )
        illustration_context = build_programme_scope_context(
            candidate_name="Illustration BA(Hons)",
            detail_name="Illustration BA(Hons)",
            url="https://example.edu/courses/illustration-ba",
            level="Bachelors",
            location="Falmouth Campus",
            mode="On-campus",
        )
        self.assertTrue(match_scoped_enrichment_rule(matching_rule, context)[0])
        self.assertFalse(
            match_scoped_enrichment_rule(matching_rule, illustration_context)[0]
        )
        different_year_context = dict(context)
        different_year_context["academicYear"] = "2026/27"
        year_specific_rule = matching_rule.model_copy(deep=True)
        year_specific_rule.scope["academicYear"] = "2025/26"
        self.assertFalse(
            match_scoped_enrichment_rule(
                year_specific_rule,
                different_year_context,
            )[0]
        )

    def test_programme_fee_table_rows_remain_separately_scoped(self):
        rules = extract_scoped_rules_from_snippets(
            [{
                "title": "International tuition fees",
                "text": (
                    "| Programme | International fee |\n"
                    "| Architecture BA(Hons) | GBP 19,950 per year |\n"
                    "| Illustration BA(Hons) | GBP 18,500 per year |\n"
                    "| Entrepreneurship MSc | GBP 22,000 per year |"
                ),
            }],
            source_url="https://example.edu/fees",
            source_page_type="fees_page",
        )
        architecture_context = build_programme_scope_context(
            candidate_name="Architecture BA(Hons)",
            detail_name="Architecture BA(Hons)",
            url="https://example.edu/courses/architecture-ba",
            level="Bachelors",
        )
        architecture_matches = [
            rule for rule in rules
            if match_scoped_enrichment_rule(rule, architecture_context)[0]
        ]
        self.assertEqual(len(architecture_matches), 1)
        self.assertIn("19,950", architecture_matches[0].value)
        self.assertNotIn("18,500", architecture_matches[0].value)
        self.assertNotIn("22,000", architecture_matches[0].value)


class DepthOneFailureIsolationTests(unittest.IsolatedAsyncioTestCase):
    def test_normal_rows_take_precedence_over_candidate_fallback(self):
        model_rows = [
            CatalogCourseRow(
                courseName="Illustration BA(Hons)",
                courseUrl="https://www.falmouth.ac.uk/study/undergraduate/illustration",
            )
        ]
        diagnostics = main.CrawlDiagnostics(
            normalExtractionAttempted=True,
        )
        warnings = []

        programmes, rows = main.finalize_normal_extraction_rows(
            extract_details=False,
            extraction_mode="catalog",
            extracted_programmes=[],
            extracted_catalog_rows=model_rows,
            candidates=[
                detail_candidate(
                    "Graphic Design BA(Hons)",
                    "https://www.falmouth.ac.uk/study/undergraduate/graphic-design",
                )
            ],
            diagnostics=diagnostics,
            warnings=warnings,
        )

        self.assertEqual(programmes, [])
        self.assertEqual(rows, model_rows)
        self.assertEqual(diagnostics.normalExtractionReturnedRows, 1)
        self.assertEqual(diagnostics.candidateFallbackRowsCreated, 0)
        self.assertEqual(
            diagnostics.finalOutputSource,
            "seed_listing_model_extraction",
        )

    def test_falmouth_like_catalog_candidates_create_fallback_rows(self):
        candidates = [
            CrawlProgrammeCandidate(
                name="Illustration BA(Hons)",
                url=(
                    "https://www.falmouth.ac.uk/study/undergraduate/"
                    "illustration"
                ),
                level="Bachelors",
                confidence=90,
                candidateKind="programme_detail",
                routeKind="course_detail",
                raw={
                    "universityName": "Falmouth University",
                    "duration": "3 years",
                    "location": "Falmouth",
                    "modeOfStudy": "Full-time",
                },
            ),
            detail_candidate(
                "Graphic Design BA(Hons)",
                "https://www.falmouth.ac.uk/study/undergraduate/graphic-design",
            ),
            detail_candidate(
                "Photography BA(Hons)",
                "https://www.falmouth.ac.uk/study/undergraduate/photography",
            ),
        ]
        diagnostics = main.CrawlDiagnostics(
            normalExtractionAttempted=True,
            candidateDiscoveryAttempted=True,
        )
        warnings = []

        programmes, rows = main.finalize_normal_extraction_rows(
            extract_details=False,
            extraction_mode="catalog",
            extracted_programmes=[],
            extracted_catalog_rows=[],
            candidates=candidates,
            diagnostics=diagnostics,
            warnings=warnings,
        )

        self.assertEqual(programmes, [])
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0].courseName, "Illustration BA(Hons)")
        self.assertEqual(
            rows[0].courseUrl,
            "https://www.falmouth.ac.uk/study/undergraduate/illustration",
        )
        self.assertEqual(rows[0].universityName, "Falmouth University")
        self.assertEqual(rows[0].duration, "3 years")
        self.assertEqual(diagnostics.normalExtractionReturnedRows, 0)
        self.assertEqual(diagnostics.candidateFallbackRowsCreated, 3)
        self.assertEqual(
            diagnostics.finalOutputSource,
            "candidate_fallback_rows",
        )
        self.assertFalse(diagnostics.candidateDiscoveryOnly)
        self.assertIn(
            "created fallback rows from discovered programme links",
            warnings[-1],
        )
        summary = main.build_frontend_diagnostics(
            extract_details=False,
            candidates=candidates,
            diagnostics=diagnostics,
            final_output_count=len(rows),
            warnings=warnings,
        )
        self.assertEqual(summary.depthOneStatus, "not_requested")
        self.assertEqual(summary.normalExtractionReturnedRows, 0)
        self.assertEqual(summary.candidateFallbackRowsCreated, 3)
        self.assertEqual(
            summary.finalOutputSource,
            "candidate_fallback_rows",
        )
        payload = CrawlResponse(
            extractionMode="catalog",
            catalogRows=rows,
            catalogRowCount=len(rows),
            frontendDiagnostics=summary,
        ).model_dump()
        self.assertEqual(len(payload["catalogRows"]), 3)

    def test_empty_normal_extraction_without_candidates_stays_empty(self):
        diagnostics = main.CrawlDiagnostics(
            normalExtractionAttempted=True,
            candidateDiscoveryAttempted=True,
        )
        warnings = []

        programmes, rows = main.finalize_normal_extraction_rows(
            extract_details=False,
            extraction_mode="catalog",
            extracted_programmes=[],
            extracted_catalog_rows=[],
            candidates=[],
            diagnostics=diagnostics,
            warnings=warnings,
        )

        self.assertEqual(programmes, [])
        self.assertEqual(rows, [])
        self.assertEqual(diagnostics.candidateFallbackRowsCreated, 0)
        self.assertEqual(
            diagnostics.finalOutputSource,
            "seed_listing_model_extraction_empty",
        )
        self.assertIn("no eligible programme candidates", warnings[-1])

    def test_depth_one_on_does_not_create_normal_candidate_fallback(self):
        diagnostics = main.CrawlDiagnostics(
            normalExtractionAttempted=True,
            finalOutputSource="seed_listing_plus_depth_one",
        )
        warnings = []

        programmes, rows = main.finalize_normal_extraction_rows(
            extract_details=True,
            extraction_mode="catalog",
            extracted_programmes=[],
            extracted_catalog_rows=[],
            candidates=[
                detail_candidate(
                    "Illustration BA(Hons)",
                    "https://www.falmouth.ac.uk/study/undergraduate/illustration",
                )
            ],
            diagnostics=diagnostics,
            warnings=warnings,
        )

        self.assertEqual(programmes, [])
        self.assertEqual(rows, [])
        self.assertEqual(diagnostics.candidateFallbackRowsCreated, 0)
        self.assertEqual(
            diagnostics.finalOutputSource,
            "seed_listing_plus_depth_one",
        )
        self.assertEqual(warnings, [])

    def test_audit_candidates_create_programme_fallback_rows(self):
        candidate = CrawlProgrammeCandidate(
            name="Marine Biology BSc(Hons)",
            url="https://example.edu/courses/marine-biology",
            level="Bachelors",
            confidence=90,
            candidateKind="programme_detail",
            routeKind="course_detail",
            raw={
                "duration": "3 years",
                "mode": "Full-time",
                "description": "Study marine ecosystems through fieldwork.",
            },
        )
        diagnostics = main.CrawlDiagnostics(
            normalExtractionAttempted=True,
        )

        programmes, rows = main.finalize_normal_extraction_rows(
            extract_details=False,
            extraction_mode="audit",
            extracted_programmes=[],
            extracted_catalog_rows=[],
            candidates=[candidate],
            diagnostics=diagnostics,
            warnings=[],
        )

        self.assertEqual(rows, [])
        self.assertEqual(len(programmes), 1)
        self.assertEqual(programmes[0].name, "Marine Biology BSc(Hons)")
        self.assertEqual(
            programmes[0].url,
            "https://example.edu/courses/marine-biology",
        )
        self.assertEqual(programmes[0].duration, "3 years")
        self.assertEqual(programmes[0].mode, "Full-time")
        self.assertIn("marine ecosystems", programmes[0].description)
        payload = CrawlResponse(
            extractionMode="audit",
            programmes=programmes,
            programmeCount=len(programmes),
        ).model_dump()
        self.assertEqual(len(payload["programmes"]), 1)

    async def test_normal_seed_extraction_runs_model_without_detail_visits(self):
        class FakeBody:
            async def inner_text(self, timeout=0):
                return (
                    "Computer Science BSc\nBusiness Management BA\n"
                    "Duration 3 years"
                )

        class FakePage:
            async def content(self):
                return (
                    "<main><h1>Courses</h1>"
                    "<article>Computer Science BSc</article>"
                    "<article>Business Management BA</article></main>"
                )

            def locator(self, _selector):
                return FakeBody()

        original_model = main.run_programme_model_extraction
        calls = {"normal_model": 0}

        async def fake_model(markdown, source_url, page_type="unknown", **_kwargs):
            calls["normal_model"] += 1
            self.assertIn("Computer Science BSc", markdown)
            self.assertEqual(page_type, "listing")
            return [
                ExtractedProgram(
                    name="Computer Science BSc",
                    url="https://example.edu/courses/computer-science",
                )
            ], "fixture-model", []

        main.run_programme_model_extraction = fake_model
        try:
            programmes, rows, model_used, warnings, debug = (
                await main.run_normal_seed_extraction_from_crawl_page(
                    page=FakePage(),
                    seed_url="https://example.edu/courses",
                    page_type="listing",
                    extraction_mode="audit",
                    filtered_links=[{
                        "text": "Computer Science BSc",
                        "href": "https://example.edu/courses/computer-science",
                    }],
                    api_diagnostics=[],
                )
            )
        finally:
            main.run_programme_model_extraction = original_model

        self.assertEqual(calls["normal_model"], 1)
        self.assertEqual(len(programmes), 1)
        self.assertEqual(rows, [])
        self.assertEqual(model_used, "fixture-model")
        self.assertEqual(warnings, [])
        self.assertGreater(debug["markdownChars"], 0)

    async def test_normal_catalog_seed_extraction_returns_final_rows(self):
        class FakeBody:
            async def inner_text(self, timeout=0):
                return "Data Science MSc\nDuration 1 year\nLondon"

        class FakePage:
            async def content(self):
                return "<main><h1>Data Science MSc</h1></main>"

            def locator(self, _selector):
                return FakeBody()

        original_model = main.run_catalog_model_extraction

        async def fake_catalog(markdown, source_url, page_type="unknown", **_kwargs):
            self.assertIn("Data Science MSc", markdown)
            return [
                CatalogCourseRow(
                    courseName="Data Science MSc",
                    courseUrl=source_url,
                )
            ], "fixture-model", {"parserWarnings": []}

        main.run_catalog_model_extraction = fake_catalog
        try:
            programmes, rows, model_used, warnings, _debug = (
                await main.run_normal_seed_extraction_from_crawl_page(
                    page=FakePage(),
                    seed_url="https://example.edu/courses",
                    page_type="listing",
                    extraction_mode="catalog",
                    filtered_links=[],
                    api_diagnostics=[],
                )
            )
        finally:
            main.run_catalog_model_extraction = original_model

        self.assertEqual(programmes, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].courseName, "Data Science MSc")
        self.assertEqual(model_used, "fixture-model")
        self.assertEqual(warnings, [])

    async def test_uncapped_summary_is_reported_without_hidden_default(self):
        request = CrawlRequest(
            url="https://example.edu/courses",
            extract_details=True,
            max_detail_pages=None,
            enrich_detail_fields=False,
        )
        _programmes, _rows, summary, tasks = (
            await main.run_detail_extraction(
                context=object(),
                candidates=[],
                request=request,
                warnings=[],
            )
        )

        self.assertEqual(summary.detailRunMode, "uncapped")
        self.assertIsNone(summary.detailCapRequested)
        self.assertIsNone(summary.detailCapApplied)
        self.assertEqual(summary.eligibleDetailCandidateCount, 0)
        self.assertEqual(summary.detailPagesPlanned, 0)
        self.assertEqual(tasks, [])

    async def test_backend_default_disables_linked_page_enrichment(self):
        candidate = detail_candidate(
            "Graphic Design BA",
            "https://example.edu/courses/graphic-design-ba",
        )
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="catalog",
            extract_details=True,
            enrich_detail_fields=True,
            max_detail_pages=None,
            detail_delay_ms=0,
        )
        original_flag = main.ENABLE_DETAIL_ENRICHMENT
        original_render = main.render_programme_detail_page_for_markdown
        original_markdown = main.build_detail_markdown_with_diagnostics
        original_extract = main.extract_single_catalog_row_from_detail_markdown
        calls = {"detail": 0, "enrichment": 0}

        async def fake_render(context, url, warnings, expand_accordions=True):
            if url == "https://example.edu/fees":
                calls["enrichment"] += 1
                return (
                    "<main><h1>Fees</h1><p>GBP 20,000.</p></main>",
                    200,
                    1,
                    [],
                    {"pageTitle": "Fees", "links": []},
                )
            calls["detail"] += 1
            return (
                "<main><h1>Graphic Design BA</h1>"
                "<p>Duration: 3 years. Entry requirements: 96 UCAS points.</p>"
                "</main>",
                200,
                1,
                [],
                {
                    "pageTitle": candidate.name,
                    "links": [{
                        "text": "Tuition fees",
                        "href": "https://example.edu/fees",
                    }],
                },
            )

        def fake_markdown(html, url, preserve_description=False):
            markdown = (
                "# Graphic Design BA\n\nDuration: 3 years. Entry "
                "requirements: 96 UCAS points. Studio modules and projects."
            )
            return markdown, {
                "sourceUsed": "rendered",
                "markdownCharsBeforeCompaction": len(markdown),
                "markdownCharsAfterCompaction": len(markdown),
                "compaction": {},
            }

        async def fake_extract(markdown, url, candidate, timing_diagnostics=None):
            return [
                CatalogCourseRow(
                    courseName=candidate.name,
                    duration="3 years",
                    ucasEntryRequirements="96 UCAS points",
                )
            ], "fixture-model", []

        main.ENABLE_DETAIL_ENRICHMENT = False
        main.render_programme_detail_page_for_markdown = fake_render
        main.build_detail_markdown_with_diagnostics = fake_markdown
        main.extract_single_catalog_row_from_detail_markdown = fake_extract
        try:
            _programmes, rows, summary, tasks = (
                await main.run_detail_extraction(
                    context=object(),
                    candidates=[candidate],
                    request=request,
                    warnings=[],
                )
            )
        finally:
            main.ENABLE_DETAIL_ENRICHMENT = original_flag
            main.render_programme_detail_page_for_markdown = original_render
            main.build_detail_markdown_with_diagnostics = original_markdown
            main.extract_single_catalog_row_from_detail_markdown = original_extract

        self.assertEqual(len(rows), 1)
        self.assertEqual(calls["detail"], 1)
        self.assertEqual(calls["enrichment"], 0)
        self.assertFalse(summary.enrichmentEnabled)
        self.assertTrue(summary.enrichmentSkipped)
        self.assertEqual(
            summary.enrichmentSkippedReason,
            "temporarily_disabled_for_depth_one_stabilization",
        )
        self.assertEqual(summary.enrichmentPagesPlanned, 0)
        self.assertEqual(summary.enrichmentPagesRendered, 0)
        self.assertEqual(summary.enrichmentPagesParsed, 0)
        self.assertEqual(
            tasks[0].fieldEnrichmentSkippedReason,
            "temporarily_disabled_for_depth_one_stabilization",
        )

    async def test_expired_internal_default_does_not_cap_nine_details(self):
        candidates = [
            detail_candidate(
                f"Creative Programme {index} BA",
                f"https://example.edu/courses/creative-programme-{index}-ba",
            )
            for index in range(9)
        ]
        uncapped_request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="catalog",
            extract_details=True,
            max_detail_pages=None,
            enrich_detail_fields=False,
            detail_delay_ms=0,
        )
        runtime = main.CrawlRuntimeBudget(
            max_runtime_ms=1,
            soft_timeout_buffer_ms=1,
            max_discovery_runtime_ms=1,
            max_detail_runtime_ms=5000,
            total_runtime_limit_explicit=False,
            detail_runtime_limit_explicit=False,
        )
        runtime.started_at -= 10
        original_render = main.render_programme_detail_page_for_markdown
        original_markdown = main.build_detail_markdown_with_diagnostics
        original_extract = main.extract_single_catalog_row_from_detail_markdown

        async def fake_render(context, url, warnings, expand_accordions=True):
            return (
                "<main><h1>Creative Programme BA</h1>"
                "<p>Duration: 3 years. Entry requirements and modules.</p>"
                "</main>",
                200,
                1,
                [],
                {"pageTitle": "", "links": []},
            )

        def fake_markdown(html, url, preserve_description=False):
            markdown = (
                "# Creative Programme BA\n\nDuration: 3 years. Entry "
                "requirements, modules, assessment and final project."
            )
            return markdown, {
                "sourceUsed": "rendered",
                "markdownCharsBeforeCompaction": len(markdown),
                "markdownCharsAfterCompaction": len(markdown),
                "compaction": {},
            }

        async def fake_extract(markdown, url, candidate, timing_diagnostics=None):
            return [
                CatalogCourseRow(
                    courseName=candidate.name,
                    duration="3 years",
                )
            ], "fixture-model", []

        main.render_programme_detail_page_for_markdown = fake_render
        main.build_detail_markdown_with_diagnostics = fake_markdown
        main.extract_single_catalog_row_from_detail_markdown = fake_extract
        try:
            _programmes, rows, summary, _tasks = (
                await main.run_detail_extraction(
                    context=object(),
                    candidates=candidates,
                    request=uncapped_request,
                    warnings=[],
                    runtime=runtime,
                )
            )
            capped_request = uncapped_request.model_copy(
                update={"max_detail_pages": 5}
            )
            _programmes, capped_rows, capped_summary, capped_tasks = (
                await main.run_detail_extraction(
                    context=object(),
                    candidates=candidates,
                    request=capped_request,
                    warnings=[],
                )
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render
            main.build_detail_markdown_with_diagnostics = original_markdown
            main.extract_single_catalog_row_from_detail_markdown = original_extract

        self.assertEqual(len(rows), 9)
        self.assertEqual(summary.detailRunMode, "uncapped")
        self.assertEqual(summary.eligibleDetailCandidateCount, 9)
        self.assertEqual(summary.detailPagesPlanned, 9)
        self.assertEqual(summary.detailPagesAttempted, 9)
        self.assertEqual(summary.detailPagesSucceeded, 9)
        self.assertEqual(summary.finalRowsReturned, 9)
        self.assertFalse(summary.stoppedByRuntimeBudget)
        self.assertEqual(summary.detailStopReason, "")

        self.assertEqual(len(capped_rows), 9)
        self.assertEqual(capped_summary.detailRunMode, "capped")
        self.assertEqual(capped_summary.detailCapRequested, 5)
        self.assertEqual(capped_summary.detailCapApplied, 5)
        self.assertEqual(capped_summary.detailPagesPlanned, 5)
        self.assertEqual(capped_summary.detailPagesAttempted, 5)
        self.assertEqual(capped_summary.detailPagesSkipped, 4)
        self.assertEqual(capped_summary.baseFallbackRowsUsed, 4)
        self.assertEqual(capped_summary.finalRowsReturned, 9)
        self.assertEqual(
            sum("max_detail_pages cap" in task.skipReason for task in capped_tasks),
            4,
        )

    async def test_uncapped_runtime_stop_marks_remaining_details_skipped(self):
        request = CrawlRequest(
            url="https://example.edu/courses",
            extract_details=True,
            max_detail_pages=None,
            enrich_detail_fields=False,
            detail_delay_ms=0,
            max_runtime_ms=15000,
        )
        candidates = [
            detail_candidate(
                f"Subject {index} BSc",
                f"https://example.edu/courses/subject-{index}-bsc",
            )
            for index in range(3)
        ]
        runtime = main.CrawlRuntimeBudget(
            max_runtime_ms=15000,
            soft_timeout_buffer_ms=3000,
            max_discovery_runtime_ms=10000,
            max_detail_runtime_ms=5000,
        )
        runtime.started_at -= 20

        _programmes, _rows, summary, tasks = (
            await main.run_detail_extraction(
                context=object(),
                candidates=candidates,
                request=request,
                warnings=[],
                runtime=runtime,
            )
        )

        self.assertTrue(summary.stoppedByRuntimeBudget)
        self.assertEqual(summary.detailCompletionStatus, "partial")
        self.assertEqual(summary.detailPagesPlanned, 3)
        self.assertEqual(summary.detailPagesAttempted, 0)
        self.assertEqual(summary.detailPagesSkipped, 3)
        self.assertEqual(summary.depthOneStatus, "partial_runtime_stop")
        self.assertEqual(summary.detailStopReason, "max_runtime_ms_exceeded")
        self.assertEqual(summary.detailStopSource, "request")
        self.assertEqual(summary.requestMaxRuntimeMs, 15000)
        self.assertTrue(
            all(task.statusDetail == "runtime_limit" for task in tasks)
        )

    async def test_short_course_detail_result_is_not_emitted(self):
        candidate = detail_candidate(
            "From Beginner to Master: Photoshop",
            "https://example.edu/study/short-courses/"
            "digital-skills-short-courses/beginner-master-photoshop",
        )
        request = CrawlRequest(
            url="https://example.edu/study/subjects",
            extractionMode="catalog",
            extract_details=True,
            enrich_detail_fields=False,
            max_detail_pages=1,
            detail_delay_ms=0,
        )
        original_render = main.render_programme_detail_page_for_markdown
        original_markdown = main.build_detail_markdown_with_diagnostics
        original_extract = main.extract_single_catalog_row_from_detail_markdown

        async def fake_render(context, url, warnings, expand_accordions=True):
            return (
                "<main><h1>From Beginner to Master: Photoshop</h1>"
                "<p>Session One covers tools. Session Two is a workshop.</p>"
                "<p>Price: £125. This is a course for adults 18+.</p></main>",
                200,
                1,
                [],
                {"pageTitle": candidate.name, "links": []},
            )

        def fake_markdown(html, url, preserve_description=False):
            markdown = (
                "# From Beginner to Master: Photoshop\n\n"
                "Session One covers tools. Session Two is a workshop.\n\n"
                "Price: £125. This is a course for adults 18+."
            )
            return markdown, {
                "sourceUsed": "rendered",
                "markdownCharsBeforeCompaction": len(markdown),
                "markdownCharsAfterCompaction": len(markdown),
                "compaction": {},
            }

        async def fake_extract(markdown, url, candidate, timing_diagnostics=None):
            return [
                CatalogCourseRow(
                    courseName=candidate.name,
                    levelOfStudy="Masters",
                )
            ], "fixture-model", []

        main.render_programme_detail_page_for_markdown = fake_render
        main.build_detail_markdown_with_diagnostics = fake_markdown
        main.extract_single_catalog_row_from_detail_markdown = fake_extract
        try:
            _programmes, rows, summary, tasks = (
                await main.run_capped_detail_extraction(
                    context=object(),
                    candidates=[candidate],
                    request=request,
                    warnings=[],
                )
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render
            main.build_detail_markdown_with_diagnostics = original_markdown
            main.extract_single_catalog_row_from_detail_markdown = original_extract

        self.assertEqual(rows, [])
        self.assertEqual(summary.nonAwardShortCourseRejectedCount, 1)
        self.assertEqual(tasks[0].status, "skipped")
        self.assertIn("non-award short course", tasks[0].skipReason)

    async def test_detail_render_crash_retries_once_and_recovers(self):
        candidate = detail_candidate(
            "Architecture BA(Hons)",
            "https://example.edu/courses/architecture-ba",
        )
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="catalog",
            extract_details=True,
            enrich_detail_fields=False,
            max_detail_pages=1,
            detail_delay_ms=0,
        )
        original_render = main.render_programme_detail_page_for_markdown
        original_markdown = main.build_detail_markdown_with_diagnostics
        original_extract = main.extract_single_catalog_row_from_detail_markdown
        calls = {"render": 0}

        async def flaky_render(context, url, warnings, expand_accordions=True):
            calls["render"] += 1
            if calls["render"] == 1:
                raise RuntimeError("Page.content: Target crashed")
            return (
                "<main><h1>Architecture BA(Hons)</h1>"
                "<p>Duration: 3 years. Entry requirements and modules are "
                "provided for this degree programme.</p></main>",
                200,
                1,
                [],
                {"pageTitle": candidate.name, "links": []},
            )

        def fake_markdown(html, url, preserve_description=False):
            markdown = (
                "# Architecture BA(Hons)\n\nDuration: 3 years. "
                "Entry requirements and modules are provided. Students develop "
                "design, construction and professional practice knowledge."
            )
            return markdown, {
                "sourceUsed": "rendered",
                "markdownCharsBeforeCompaction": len(markdown),
                "markdownCharsAfterCompaction": len(markdown),
                "compaction": {},
            }

        async def fake_extract(markdown, url, candidate, timing_diagnostics=None):
            return [
                CatalogCourseRow(
                    courseName=candidate.name,
                    levelOfStudy="Bachelors",
                )
            ], "fixture-model", []

        main.render_programme_detail_page_for_markdown = flaky_render
        main.build_detail_markdown_with_diagnostics = fake_markdown
        main.extract_single_catalog_row_from_detail_markdown = fake_extract
        try:
            _programmes, rows, summary, tasks = (
                await main.run_capped_detail_extraction(
                    context=object(),
                    candidates=[candidate],
                    request=request,
                    warnings=[],
                )
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render
            main.build_detail_markdown_with_diagnostics = original_markdown
            main.extract_single_catalog_row_from_detail_markdown = original_extract

        self.assertEqual(
            len(rows),
            1,
            [(task.status, task.statusDetail, task.errorMessage) for task in tasks],
        )
        self.assertEqual(calls["render"], 2)
        self.assertEqual(summary.detailPageCrashCount, 1)
        self.assertEqual(summary.detailRetriesAttempted, 1)
        self.assertEqual(summary.detailRetriesSucceeded, 1)
        self.assertEqual(summary.detailCompletionStatus, "complete")
        self.assertEqual(tasks[0].status, "succeeded")

    async def test_one_model_failure_does_not_stop_remaining_details(self):
        candidates = [
            detail_candidate(
                "Broken Model BSc",
                "https://example.edu/courses/broken-model-bsc",
            ),
            detail_candidate(
                "Working Model BSc",
                "https://example.edu/courses/working-model-bsc",
            ),
            detail_candidate(
                "Broken JSON BSc",
                "https://example.edu/courses/broken-json-bsc",
            ),
        ]
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="catalog",
            extract_details=True,
            enrich_detail_fields=False,
            max_detail_pages=3,
            detail_delay_ms=0,
        )
        original_render = main.render_programme_detail_page_for_markdown
        original_markdown = main.build_detail_markdown_with_diagnostics
        original_extract = main.extract_single_catalog_row_from_detail_markdown

        async def fake_render(context, url, warnings, expand_accordions=True):
            return (
                "<main><h1>Course BSc</h1><p>Duration: 3 years. Entry "
                "requirements, modules and degree information.</p></main>",
                200,
                1,
                [],
                {"pageTitle": "", "links": []},
            )

        def fake_markdown(html, url, preserve_description=False):
            markdown = (
                "# Course BSc\n\nDuration: 3 years. Entry requirements, "
                "modules and degree information. Students complete taught "
                "subjects, assessment and an independent final project."
            )
            return markdown, {
                "sourceUsed": "rendered",
                "markdownCharsBeforeCompaction": len(markdown),
                "markdownCharsAfterCompaction": len(markdown),
                "compaction": {},
            }

        async def fake_extract(markdown, url, candidate, timing_diagnostics=None):
            if "broken-model" in url:
                raise RuntimeError("OpenRouter 502 upstream failure")
            if "broken-json" in url:
                raise ValueError(
                    "Could not parse catalog JSON response and recovery found no valid rows"
                )
            return [
                CatalogCourseRow(
                    courseName=candidate.name,
                    levelOfStudy="Bachelors",
                )
            ], "fixture-model", []

        main.render_programme_detail_page_for_markdown = fake_render
        main.build_detail_markdown_with_diagnostics = fake_markdown
        main.extract_single_catalog_row_from_detail_markdown = fake_extract
        try:
            _programmes, rows, summary, tasks = (
                await main.run_capped_detail_extraction(
                    context=object(),
                    candidates=candidates,
                    request=request,
                    warnings=[],
                )
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render
            main.build_detail_markdown_with_diagnostics = original_markdown
            main.extract_single_catalog_row_from_detail_markdown = original_extract

        self.assertEqual(len(rows), 3)
        self.assertEqual(summary.detailModelFailureCount, 1)
        self.assertEqual(summary.detailJsonParseFailureCount, 1)
        self.assertEqual(summary.detailPagesAttempted, 3)
        self.assertEqual(summary.detailCompletionStatus, "complete")
        self.assertEqual(summary.baseRowsCreated, 3)
        self.assertEqual(summary.baseFallbackRowsUsed, 2)
        self.assertEqual(summary.finalRowsReturned, 3)
        self.assertEqual(summary.rowsDroppedAfterCandidateDiscovery, 0)
        self.assertEqual(summary.rowPreservationStatus, "complete")
        self.assertEqual([task.status for task in tasks].count("failed"), 2)
        self.assertEqual([task.status for task in tasks].count("succeeded"), 1)
        failed_tasks = [task for task in tasks if task.status == "failed"]
        self.assertTrue(all(task.baseFallbackUsed for task in failed_tasks))
        self.assertTrue(all(task.detailStatus == "failed" for task in failed_tasks))

    async def test_nine_candidates_with_five_detail_successes_return_nine_rows(self):
        candidates = [
            detail_candidate(
                f"Creative Programme {index} BA",
                f"https://example.edu/courses/creative-programme-{index}-ba",
            )
            for index in range(9)
        ]
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="catalog",
            extract_details=True,
            enrich_detail_fields=False,
            max_detail_pages=None,
            detail_delay_ms=0,
        )
        original_render = main.render_programme_detail_page_for_markdown
        original_markdown = main.build_detail_markdown_with_diagnostics
        original_extract = main.extract_single_catalog_row_from_detail_markdown

        async def fake_render(context, url, warnings, expand_accordions=True):
            return (
                "<main><h1>Creative Programme BA</h1>"
                "<p>Duration: 3 years. Course modules and entry requirements.</p></main>",
                200,
                1,
                [],
                {"pageTitle": "", "links": []},
            )

        def fake_markdown(html, url, preserve_description=False):
            markdown = (
                "# Creative Programme BA\n\nDuration: 3 years. "
                "Course modules, assessment, entry requirements and project work."
            )
            return markdown, {
                "sourceUsed": "rendered",
                "markdownCharsBeforeCompaction": len(markdown),
                "markdownCharsAfterCompaction": len(markdown),
                "compaction": {},
            }

        async def fake_extract(markdown, url, candidate, timing_diagnostics=None):
            index = int(url.rsplit("-", 2)[1])
            if index >= 5:
                raise ValueError("invalid JSON response")
            return [
                CatalogCourseRow(
                    courseName=candidate.name,
                    duration="3 years",
                )
            ], "fixture-model", []

        main.render_programme_detail_page_for_markdown = fake_render
        main.build_detail_markdown_with_diagnostics = fake_markdown
        main.extract_single_catalog_row_from_detail_markdown = fake_extract
        try:
            _programmes, rows, summary, tasks = (
                await main.run_detail_extraction(
                    context=object(),
                    candidates=candidates,
                    request=request,
                    warnings=[],
                )
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render
            main.build_detail_markdown_with_diagnostics = original_markdown
            main.extract_single_catalog_row_from_detail_markdown = original_extract

        self.assertEqual(len(rows), 9)
        self.assertEqual(summary.eligibleDetailCandidateCount, 9)
        self.assertEqual(summary.baseRowsCreated, 9)
        self.assertEqual(summary.detailPagesPlanned, 9)
        self.assertEqual(summary.detailPagesAttempted, 9)
        self.assertEqual(summary.detailPagesSucceeded, 5)
        self.assertEqual(summary.detailPagesFailed, 4)
        self.assertEqual(summary.baseFallbackRowsUsed, 4)
        self.assertEqual(summary.finalRowsReturned, 9)
        self.assertEqual(summary.rowsDroppedAfterCandidateDiscovery, 0)
        self.assertEqual(summary.rowPreservationStatus, "complete")
        self.assertEqual(summary.depthOneStatus, "complete_with_fallbacks")
        self.assertEqual(
            [task.detailStatus for task in tasks].count("failed"),
            4,
        )

    async def test_normal_listing_rows_remain_when_detail_render_fails(self):
        candidate = detail_candidate(
            "Architecture BA(Hons)",
            "https://example.edu/courses/architecture-ba",
        )
        base_rows = [
            CatalogCourseRow(
                courseName="Architecture BA(Hons)",
                courseUrl=candidate.url,
                levelOfStudy="Bachelors",
                location="London",
            ),
            CatalogCourseRow(
                courseName="Illustration BA(Hons)",
                courseUrl="https://example.edu/courses/illustration-ba",
                levelOfStudy="Bachelors",
            ),
            CatalogCourseRow(
                courseName="Photography BA(Hons)",
                courseUrl="https://example.edu/courses/photography-ba",
                levelOfStudy="Bachelors",
            ),
        ]
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="catalog",
            extract_details=True,
            enrich_detail_fields=False,
            detail_delay_ms=0,
        )
        original_render = main.render_programme_detail_page_for_markdown

        async def failing_render(context, url, warnings, expand_accordions=True):
            raise RuntimeError("fixture detail render failure")

        main.render_programme_detail_page_for_markdown = failing_render
        try:
            _programmes, rows, summary, tasks = await main.run_detail_extraction(
                context=object(),
                candidates=[candidate],
                request=request,
                warnings=[],
                base_catalog_rows=base_rows,
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render

        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0].location, "London")
        self.assertEqual(summary.baseRowsCreated, 3)
        self.assertEqual(summary.baseFallbackRowsUsed, 1)
        self.assertEqual(summary.finalRowsReturned, 3)
        self.assertEqual(summary.rowsDroppedAfterCandidateDiscovery, 0)
        self.assertTrue(tasks[0].baseFallbackUsed)
        self.assertEqual(tasks[0].detailSourceUsed, "base_listing_fallback")

    async def test_healthy_seed_candidates_short_circuit_source_rendering(self):
        candidates = [
            detail_candidate(
                f"Business Management MSc {index}",
                f"https://example.edu/programmes/business-management-{index}",
            )
            for index in range(5)
        ]
        request = CrawlRequest(
            url="https://example.edu/subjects/business-management",
            discover_sources=True,
        )
        warnings = []

        summary, source_pages, programmes, next_sources, support_sources = (
            await main.run_source_discovery(
                context=object(),
                seed_page=object(),
                seed_url=str(request.url),
                existing_seed_candidates=candidates,
                request=request,
                warnings=warnings,
            )
        )

        self.assertTrue(summary.enabled)
        self.assertEqual(source_pages, [])
        self.assertEqual(programmes, [])
        self.assertEqual(next_sources, [])
        self.assertEqual(support_sources, [])
        self.assertTrue(any("healthy-candidate threshold" in item for item in warnings))

    async def test_full_listing_link_discovery_is_not_truncated_to_max_pages(self):
        links = [
            {
                "text": f"Subject {index} BSc",
                "href": f"https://example.edu/courses/subject-{index}-bsc",
                "title": "",
                "aria": "",
            }
            for index in range(90)
        ]

        class FakeLocator:
            async def inner_text(self, timeout=3000):
                return "Browse all undergraduate courses and degree programmes"

        class FakePage:
            async def eval_on_selector_all(self, selector, script):
                return links

            def locator(self, selector):
                return FakeLocator()

        filtered, _rejected, diagnostics = (
            await main.collect_and_filter_programme_links(
                page=FakePage(),
                seed_url="https://example.edu/courses",
                max_pages=20,
            )
        )

        self.assertEqual(diagnostics.candidateLinksFound, 90)
        self.assertEqual(diagnostics.linksAfterFiltering, 90)
        self.assertEqual(len(filtered), 90)
        self.assertIn(
            "https://example.edu/courses/subject-89-bsc",
            {item["href"] for item in filtered},
        )

    async def test_exhausted_total_runtime_does_not_skip_planned_detail_pages(self):
        candidates = [
            detail_candidate(
                f"Subject {index} BSc",
                f"https://example.edu/courses/subject-{index}-bsc",
            )
            for index in range(3)
        ]
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="catalog",
            extract_details=True,
            enrich_detail_fields=False,
            max_detail_pages=3,
            max_model_calls_per_request=1,
            detail_delay_ms=0,
        )
        runtime = main.CrawlRuntimeBudget(
            max_runtime_ms=1,
            soft_timeout_buffer_ms=1,
            max_discovery_runtime_ms=1,
            max_detail_runtime_ms=5000,
        )
        runtime.started_at -= 100

        original_render = main.render_programme_detail_page_for_markdown
        original_markdown = main.build_detail_markdown_with_diagnostics
        original_extract = main.extract_single_catalog_row_from_detail_markdown
        calls = {"render": 0, "model": 0}

        async def fake_render(context, url, warnings, expand_accordions=True):
            calls["render"] += 1
            return (
                "<main><h1>Subject BSc</h1><p>Duration: 3 years. "
                "Entry requirements, modules, location, study mode, fees and "
                "application information are provided for this programme.</p></main>",
                200,
                1,
                [],
                {"pageTitle": "Subject BSc", "links": []},
            )

        def fake_markdown(html, url, preserve_description=False):
            markdown = (
                "# Subject BSc\n\nDuration: 3 years. Entry requirements and "
                "programme modules are available for this course."
            )
            return markdown, {
                "pageType": "detail",
                "sourceUsed": "rendered",
                "rawMarkdownChars": len(markdown),
                "compactedMarkdownChars": len(markdown),
                "compactionStrategy": "semantic_detail_sections",
                "chunkCount": 1,
                "markdownCharsBeforeCompaction": len(markdown),
                "markdownCharsAfterCompaction": len(markdown),
                "compaction": {},
            }

        async def fake_extract(markdown, url, candidate, timing_diagnostics=None):
            calls["model"] += 1
            return [
                CatalogCourseRow(
                    courseName=candidate.name,
                    duration="3 years",
                )
            ], "fixture-model", []

        main.render_programme_detail_page_for_markdown = fake_render
        main.build_detail_markdown_with_diagnostics = fake_markdown
        main.extract_single_catalog_row_from_detail_markdown = fake_extract
        try:
            _programmes, rows, summary, tasks = (
                await main.run_capped_detail_extraction(
                    context=object(),
                    candidates=candidates,
                    request=request,
                    warnings=[],
                    runtime=runtime,
                )
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render
            main.build_detail_markdown_with_diagnostics = original_markdown
            main.extract_single_catalog_row_from_detail_markdown = original_extract

        self.assertEqual(
            len(rows),
            3,
            [(task.status, task.statusDetail, task.errorMessage) for task in tasks],
        )
        self.assertEqual(calls, {"render": 3, "model": 3})
        self.assertEqual(summary.detailPagesPlanned, 3)
        self.assertEqual(summary.detailPagesAttempted, 3)
        self.assertEqual(summary.detailPagesSucceeded, 3)
        self.assertEqual(summary.detailCompletionStatus, "complete")
        self.assertTrue(summary.depthOneReady)
        self.assertFalse(summary.stoppedByRuntimeBudget)
        self.assertTrue(all(task.status == "succeeded" for task in tasks if task.selected))

    async def test_exhausted_total_runtime_does_not_skip_shared_enrichment(self):
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="catalog",
            extract_details=True,
            max_field_enrichment_links_per_programme=1,
            max_total_field_enrichment_pages=2,
        )
        plan = build_cross_programme_enrichment_plan(
            [{
                "programmeKey": "catalog:0",
                "programmeName": "Architecture BA(Hons)",
                "programmeUrl": "https://example.edu/courses/architecture-ba",
                "targetFields": ["fees"],
                "links": [{
                    "text": "Tuition fees",
                    "href": "https://example.edu/fees",
                }],
                "programmeContext": build_programme_scope_context(
                    candidate_name="Architecture BA(Hons)",
                    detail_name="Architecture BA(Hons)",
                    url="https://example.edu/courses/architecture-ba",
                    level="Bachelors",
                ),
            }],
            max_links_per_programme=1,
        )
        runtime = main.CrawlRuntimeBudget(
            max_runtime_ms=1,
            soft_timeout_buffer_ms=1,
            max_discovery_runtime_ms=1,
            max_detail_runtime_ms=5000,
        )
        runtime.started_at -= 100
        original_render = main.render_programme_detail_page_for_markdown

        async def fake_render(context, url, warnings, expand_accordions=True):
            return (
                "<main><h1>Tuition fees</h1>"
                "<h2>All undergraduate courses</h2>"
                "<p>International tuition fee: GBP 19,500 per year.</p></main>",
                200,
                1,
                [],
                {"pageTitle": "Tuition fees", "links": []},
            )

        main.render_programme_detail_page_for_markdown = fake_render
        try:
            stats = await main.execute_unique_enrichment_pages(
                browser_context=object(),
                plan=plan,
                request=request,
                runtime=runtime,
                warnings=[],
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render

        page = next(iter(plan["pages"].values()))
        self.assertEqual(stats["pagesRendered"], 1)
        self.assertEqual(stats["pagesParsed"], 1)
        self.assertEqual(stats["pagesSkipped"], 0)
        self.assertEqual(page["status"], "parsed_rules")
        self.assertGreaterEqual(page["chunkCount"], 1)

    async def test_target_crash_isolated_and_recorded(self):
        candidates = [
            detail_candidate(
                "Crashed Course BSc",
                "https://example.edu/courses/crashed-course-bsc",
            ),
            detail_candidate(
                "Working Course BSc",
                "https://example.edu/courses/working-course-bsc",
            ),
        ]
        request = CrawlRequest(
            url="https://example.edu/courses/undergraduate",
            extractionMode="catalog",
            extract_details=True,
            enrich_detail_fields=False,
            max_detail_pages=2,
            max_model_calls_per_request=2,
            detail_delay_ms=0,
        )
        original_render = main.render_programme_detail_page_for_markdown
        original_markdown = main.build_detail_markdown_with_diagnostics
        original_extract = main.extract_single_catalog_row_from_detail_markdown

        async def fake_render(context, url, warnings, expand_accordions=True):
            if "crashed-course" in url:
                raise RuntimeError("Page.content: Target crashed")
            return (
                "<main><h1>Working Course BSc</h1>"
                "<p>This programme contains enough rendered academic content "
                "for successful detail extraction and validation.</p></main>",
                200,
                5,
                [],
                {"pageTitle": "Working Course BSc", "links": []},
            )

        def fake_markdown(html, url, preserve_description=False):
            markdown = (
                "# Working Course BSc\n\nDuration: 3 years. This programme "
                "contains modules, requirements, location and study information."
            )
            return markdown, {
                "sourceUsed": "rendered",
                "markdownCharsBeforeCompaction": len(markdown),
                "markdownCharsAfterCompaction": len(markdown),
                "compaction": {},
            }

        async def fake_extract(markdown, url, candidate, timing_diagnostics=None):
            return [
                CatalogCourseRow(
                    courseName=candidate.name,
                    levelOfStudy="Bachelors",
                    duration="3 years",
                )
            ], "fixture-model", []

        main.render_programme_detail_page_for_markdown = fake_render
        main.build_detail_markdown_with_diagnostics = fake_markdown
        main.extract_single_catalog_row_from_detail_markdown = fake_extract
        try:
            _programmes, rows, summary, tasks = (
                await main.run_capped_detail_extraction(
                    context=object(),
                    candidates=candidates,
                    request=request,
                    warnings=[],
                )
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render
            main.build_detail_markdown_with_diagnostics = original_markdown
            main.extract_single_catalog_row_from_detail_markdown = original_extract

        self.assertEqual(len(rows), 2)
        self.assertEqual(summary.detailPagesFailed, 1)
        crashed = next(task for task in tasks if "Crashed" in task.candidateName)
        self.assertTrue(crashed.renderCrash)
        self.assertIn("Target crashed", crashed.renderCrashReason)
        self.assertEqual(crashed.statusDetail, "render_failed")

    async def test_cross_programme_shared_page_renders_once_and_matches_ten_times(self):
        candidates = [
            detail_candidate(
                f"Subject {index} BSc",
                f"https://example.edu/courses/subject-{index}-bsc",
            )
            for index in range(10)
        ]
        request = CrawlRequest(
            url="https://example.edu/courses/undergraduate",
            extractionMode="catalog",
            extract_details=True,
            max_detail_pages=10,
            max_model_calls_per_request=10,
            max_field_enrichment_links_per_programme=1,
            max_total_field_enrichment_pages=3,
            detail_delay_ms=0,
        )
        original_render = main.render_programme_detail_page_for_markdown
        original_markdown = main.build_detail_markdown_with_diagnostics
        original_extract = main.extract_single_catalog_row_from_detail_markdown
        original_enrichment_flag = main.ENABLE_DETAIL_ENRICHMENT
        calls = {"detail": 0, "enrichment": 0}

        async def fake_render(context, url, warnings, expand_accordions=True):
            if url.rstrip("/") == "https://example.edu/fees":
                calls["enrichment"] += 1
                return (
                    "<main><h1>Tuition fees</h1>"
                    "<h2>All undergraduate courses international fees</h2>"
                    "<p>All undergraduate courses require an international fee "
                    "of GBP 19,950 per year unless otherwise stated.</p></main>",
                    200,
                    8,
                    [],
                    {"pageTitle": "Tuition fees", "links": []},
                )
            calls["detail"] += 1
            title = url.rsplit("/", 1)[-1].replace("-", " ").title()
            return (
                f"<main><h1>{title}</h1><p>Duration: 3 years.</p>"
                "<p>This programme includes academic study, practical projects, "
                "professional development and an independent final project.</p></main>",
                200,
                4,
                [],
                {
                    "pageTitle": title,
                    "links": [{
                        "text": "Tuition fees",
                        "href": (
                            "https://example.edu/fees?utm_source=detail"
                            if calls["detail"] % 2
                            else "https://example.edu/fees/#undergraduate"
                        ),
                    }],
                },
            )

        def fake_markdown(html, url, preserve_description=False):
            markdown = (
                "# Course\n\nDuration: 3 years. Programme detail content with "
                "location, study mode, entry requirements, course structure, "
                "learning outcomes and academic information."
            )
            return markdown, {
                "sourceUsed": "rendered",
                "markdownCharsBeforeCompaction": len(markdown),
                "markdownCharsAfterCompaction": len(markdown),
                "compaction": {},
            }

        async def fake_extract(markdown, url, candidate, timing_diagnostics=None):
            return [
                CatalogCourseRow(
                    courseName=candidate.name,
                    levelOfStudy="Bachelors",
                    duration="3 years",
                )
            ], "fixture-model", []

        main.render_programme_detail_page_for_markdown = fake_render
        main.build_detail_markdown_with_diagnostics = fake_markdown
        main.extract_single_catalog_row_from_detail_markdown = fake_extract
        main.ENABLE_DETAIL_ENRICHMENT = True
        try:
            _programmes, rows, summary, tasks = (
                await main.run_capped_detail_extraction(
                    context=object(),
                    candidates=candidates,
                    request=request,
                    warnings=[],
                )
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render
            main.build_detail_markdown_with_diagnostics = original_markdown
            main.extract_single_catalog_row_from_detail_markdown = original_extract
            main.ENABLE_DETAIL_ENRICHMENT = original_enrichment_flag

        self.assertEqual(len(rows), 10)
        self.assertEqual(calls["detail"], 10)
        self.assertEqual(calls["enrichment"], 1)
        self.assertEqual(summary.uniqueEnrichmentPagesDiscovered, 1)
        self.assertEqual(summary.uniqueEnrichmentPagesRendered, 1)
        self.assertEqual(summary.enrichmentAvoidedDuplicateFetches, 9)
        self.assertEqual(summary.uniqueEnrichmentFieldsFilled, 10)
        self.assertTrue(all("19,950" in row.fees for row in rows))
        selected_tasks = [task for task in tasks if task.selected]
        self.assertEqual(
            sum(task.fieldEnrichmentPagesFetched for task in selected_tasks),
            1,
        )
        self.assertEqual(
            sum(task.fieldEnrichmentPagesFromCache for task in selected_tasks),
            9,
        )
        self.assertTrue(all(task.essentialFieldsRequired for task in tasks if task.selected))

    async def test_negative_shared_page_cache_does_not_rerender(self):
        inputs = [{
            "programmeKey": "one",
            "programmeUrl": "https://example.edu/courses/one-bsc",
            "targetFields": ["fees"],
            "links": [{
                "text": "Tuition fees",
                "href": "https://example.edu/fees#undergraduate",
            }],
            "programmeContext": {},
            "diagnostic": main.CrawlDetailExtractionDiagnostic(),
            "record": CatalogCourseRow(
                courseName="One BSc",
                levelOfStudy="Bachelors",
            ),
        }]
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="catalog",
            max_total_field_enrichment_pages=2,
        )
        cache = {}
        calls = {"count": 0}
        original_render = main.render_programme_detail_page_for_markdown

        async def fake_render(context, url, warnings, expand_accordions=True):
            calls["count"] += 1
            return (
                "<main><h1>Tuition fees</h1><p>Contact the fees team for information.</p></main>",
                200,
                5,
                [],
                {"pageTitle": "Tuition fees", "links": []},
            )

        main.render_programme_detail_page_for_markdown = fake_render
        try:
            first_plan = build_cross_programme_enrichment_plan(inputs)
            await main.execute_unique_enrichment_pages(
                browser_context=object(),
                plan=first_plan,
                request=request,
                runtime=None,
                warnings=[],
                cache=cache,
            )
            second_plan = build_cross_programme_enrichment_plan(inputs)
            second_stats = await main.execute_unique_enrichment_pages(
                browser_context=object(),
                plan=second_plan,
                request=request,
                runtime=None,
                warnings=[],
                cache=cache,
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render

        self.assertEqual(calls["count"], 1)
        self.assertEqual(
            next(iter(first_plan["pages"].values()))["status"],
            "no_relevant_rules_for_requested_fields",
        )
        self.assertEqual(second_stats["pagesFromCache"], 1)

    async def test_shared_page_model_parses_once_for_multiple_programmes(self):
        inputs = []
        for index in range(2):
            context = build_programme_scope_context(
                candidate_name=f"Subject {index} BSc",
                detail_name=f"Subject {index} BSc",
                url=f"https://example.edu/courses/subject-{index}-bsc",
                level="Bachelors",
            )
            inputs.append({
                "programmeKey": f"programme-{index}",
                "programmeName": f"Subject {index} BSc",
                "programmeUrl": context["programmeUrl"],
                "targetFields": ["fees"],
                "links": [{
                    "text": "Tuition fees",
                    "href": "https://example.edu/fees",
                }],
                "programmeContext": context,
                "diagnostic": main.CrawlDetailExtractionDiagnostic(),
                "record": CatalogCourseRow(
                    courseName=f"Subject {index} BSc",
                    levelOfStudy="Bachelors",
                ),
            })
        plan = build_cross_programme_enrichment_plan(inputs)
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="catalog",
        )
        original_render = main.render_programme_detail_page_for_markdown
        original_model = main.run_scoped_enrichment_model_extraction
        original_api_key = main.OPENROUTER_API_KEY
        calls = {"render": 0, "model": 0}

        async def fake_render(context, url, warnings, expand_accordions=True):
            calls["render"] += 1
            return (
                "<main><h1>Tuition fees</h1><p>See the current undergraduate "
                "tuition schedule below for the applicable annual amount.</p></main>",
                200,
                5,
                [],
                {"pageTitle": "Tuition fees", "links": []},
            )

        async def fake_model(
            snippets,
            *,
            target_context=None,
            target_fields=None,
            programme_contexts=None,
            source_url,
            page_type,
        ):
            calls["model"] += 1
            return [
                ScopedEnrichmentRule(
                    fieldName="fee_international",
                    value="GBP 19,950 per year",
                    normalizedValue="GBP 19,950 per year",
                    sourceUrl=source_url,
                    sourcePageType=page_type,
                    confidence=4,
                    scope={
                        "level": "undergraduate",
                        "feeStatus": "international",
                        "appliesUnlessOtherwiseStated": True,
                    },
                )
            ], {"modelCallElapsedMs": 3, "parseElapsedMs": 1}

        main.render_programme_detail_page_for_markdown = fake_render
        main.run_scoped_enrichment_model_extraction = fake_model
        main.OPENROUTER_API_KEY = "fixture-key"
        try:
            await main.execute_unique_enrichment_pages(
                browser_context=object(),
                plan=plan,
                request=request,
                runtime=None,
                warnings=[],
                cache={},
            )
            updated, stats = main.apply_cross_programme_enrichment_plan(
                plan=plan,
                extraction_mode="catalog",
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render
            main.run_scoped_enrichment_model_extraction = original_model
            main.OPENROUTER_API_KEY = original_api_key

        self.assertEqual(calls["render"], 1)
        self.assertEqual(calls["model"], 1)
        self.assertEqual(stats["fieldsFilled"], 2)
        self.assertTrue(all("19,950" in item["record"].fees for item in updated))

    async def test_generic_detail_result_is_rejected(self):
        candidate = detail_candidate(
            "Architecture BA(Hons)",
            "https://example.edu/courses/architecture-ba",
        )
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="catalog",
            extract_details=True,
            enrich_detail_fields=False,
            max_detail_pages=1,
            max_model_calls_per_request=1,
            detail_delay_ms=0,
        )
        original_render = main.render_programme_detail_page_for_markdown
        original_markdown = main.build_detail_markdown_with_diagnostics
        original_extract = main.extract_single_catalog_row_from_detail_markdown

        async def fake_render(context, url, warnings, expand_accordions=True):
            return (
                "<main><h1>Architecture BA(Hons)</h1>"
                "<p>Programme detail content with duration and requirements.</p></main>",
                200,
                5,
                [],
                {"pageTitle": "Architecture BA(Hons)", "links": []},
            )

        def fake_markdown(html, url):
            markdown = (
                "# Architecture BA(Hons)\n\nProgramme detail content with "
                "duration, entry requirements, fees, modules, location and mode."
            )
            return markdown, {
                "sourceUsed": "rendered",
                "markdownCharsBeforeCompaction": len(markdown),
                "markdownCharsAfterCompaction": len(markdown),
            }

        async def fake_extract(markdown, url, candidate, timing_diagnostics=None):
            return [CatalogCourseRow(courseName="Online courses")], "fixture-model", []

        main.render_programme_detail_page_for_markdown = fake_render
        main.build_detail_markdown_with_diagnostics = fake_markdown
        main.extract_single_catalog_row_from_detail_markdown = fake_extract
        try:
            _programmes, rows, summary, tasks = (
                await main.run_capped_detail_extraction(
                    context=object(),
                    candidates=[candidate],
                    request=request,
                    warnings=[],
                )
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render
            main.build_detail_markdown_with_diagnostics = original_markdown
            main.extract_single_catalog_row_from_detail_markdown = original_extract

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].courseName, candidate.name)
        self.assertEqual(summary.detailPagesFailed, 1)
        self.assertEqual(summary.baseFallbackRowsUsed, 1)
        self.assertEqual(summary.rowsDroppedAfterCandidateDiscovery, 0)
        self.assertEqual(tasks[0].statusDetail, "generic_detail_result")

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

        self.assertEqual(len(programmes), 3)
        self.assertEqual(catalog_rows, [])
        self.assertEqual(summary.detailPagesVisited, 3)
        self.assertEqual(summary.detailPagesSucceeded, 2)
        self.assertEqual(summary.detailPagesFailed, 1)
        self.assertEqual(summary.baseFallbackRowsUsed, 1)
        self.assertEqual(summary.finalRowsReturned, 3)
        self.assertEqual(summary.rowsDroppedAfterCandidateDiscovery, 0)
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

    async def test_timing_and_expansion_diagnostics_are_recorded(self):
        candidate = detail_candidate(
            "Architecture BA(Hons)",
            "https://example.edu/courses/architecture-ba",
        )
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="catalog",
            extract_details=True,
            enrich_detail_fields=False,
            max_detail_pages=1,
            max_model_calls_per_request=1,
            detail_delay_ms=0,
        )
        original_render = main.render_programme_detail_page_for_markdown
        original_markdown = main.build_detail_markdown_with_diagnostics
        original_extract = main.extract_single_catalog_row_from_detail_markdown

        async def fake_render(context, url, warnings, expand_accordions=True):
            return (
                "<main><h1>Architecture BA(Hons)</h1>"
                "<p>Duration: 3 years. Location: Falmouth Campus.</p>"
                "<p>Entry requirements: 96 UCAS points. IELTS 6.0.</p></main>",
                200,
                25,
                [],
                {
                    "pageTitle": "Architecture BA(Hons)",
                    "links": [],
                    "accordionExpansionElapsedMs": 7,
                    "accordionsFound": 3,
                    "accordionsExpanded": 2,
                    "tabsFound": 1,
                    "tabsExpanded": 1,
                    "modalsAttempted": 1,
                    "modalsExpanded": 1,
                    "expansionErrors": [],
                },
            )

        def fake_markdown(html, url):
            markdown = (
                "# Architecture BA(Hons)\n\nDuration: 3 years.\n\n"
                "Entry requirements: 96 UCAS points. IELTS 6.0.\n\n"
                "Course structure includes studio modules, professional practice, "
                "and a final independent architecture project."
            )
            return markdown, {
                "sourceUsed": "rendered",
                "markdownCharsBeforeCompaction": len(markdown) + 500,
                "markdownCharsAfterCompaction": len(markdown),
                "htmlCleanupElapsedMs": 2,
                "markdownConversionElapsedMs": 3,
                "markdownCompactionElapsedMs": 4,
            }

        async def fake_extract(markdown, url, candidate, timing_diagnostics=None):
            if timing_diagnostics is not None:
                timing_diagnostics["modelCallElapsedMs"] = 11
                timing_diagnostics["parseElapsedMs"] = 5
            return [
                CatalogCourseRow(
                    courseName="Architecture BA(Hons)",
                    duration="3 years",
                    ucasEntryRequirements="96 UCAS points",
                )
            ], "fixture-model", []

        main.render_programme_detail_page_for_markdown = fake_render
        main.build_detail_markdown_with_diagnostics = fake_markdown
        main.extract_single_catalog_row_from_detail_markdown = fake_extract
        try:
            _programmes, rows, summary, tasks = (
                await main.run_capped_detail_extraction(
                    context=object(),
                    candidates=[candidate],
                    request=request,
                    warnings=[],
                )
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render
            main.build_detail_markdown_with_diagnostics = original_markdown
            main.extract_single_catalog_row_from_detail_markdown = original_extract

        self.assertEqual(len(rows), 1)
        task = tasks[0]
        self.assertTrue(task.taskStartedAt)
        self.assertGreaterEqual(task.taskElapsedMs, 0)
        self.assertEqual(task.renderElapsedMs, 25)
        self.assertEqual(task.accordionExpansionElapsedMs, 7)
        self.assertEqual(task.markdownCompactionElapsedMs, 4)
        self.assertEqual(task.modelCallElapsedMs, 11)
        self.assertEqual(task.parseElapsedMs, 5)
        self.assertEqual(task.accordionsFound, 3)
        self.assertEqual(task.accordionsExpanded, 2)
        self.assertEqual(task.tabsExpanded, 1)
        self.assertEqual(task.modalsExpanded, 1)
        self.assertFalse(task.fieldEnrichmentAttempted)
        self.assertEqual(
            task.fieldEnrichmentSkippedReason,
            "temporarily_disabled_for_depth_one_stabilization",
        )
        self.assertEqual(summary.detailTotalRenderElapsedMs, 25)
        self.assertEqual(summary.detailTotalModelElapsedMs, 11)
        self.assertEqual(summary.detailTotalParseElapsedMs, 5)
        self.assertEqual(summary.detailTotalCompactionElapsedMs, 4)

    async def test_scoped_enrichment_cache_fetches_once_and_matches_each_programme(self):
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="audit",
            extract_details=True,
            max_field_enrichment_links_per_programme=1,
            max_total_field_enrichment_pages=2,
            detail_delay_ms=0,
        )
        link = {
            "text": "English language requirements",
            "href": "https://example.edu/admissions/english-requirements",
        }
        cache = {}
        state = {"pagesFetched": 0}
        original_render = main.render_programme_detail_page_for_markdown
        calls = {"count": 0}

        async def fake_render(context, url, warnings, expand_accordions=True):
            calls["count"] += 1
            return (
                "<main><h1>English language requirements</h1>"
                "<h2>Undergraduate</h2>"
                "<p>All undergraduate courses require IELTS 6.0 overall "
                "unless otherwise stated.</p>"
                "<h2>Computer Science</h2>"
                "<p>Computer Science UCAS 96 points.</p></main>",
                200,
                10,
                [],
                {
                    "pageTitle": "English language requirements",
                    "links": [],
                    "accordionExpansionElapsedMs": 2,
                    "accordionsFound": 1,
                    "accordionsExpanded": 1,
                },
            )

        main.render_programme_detail_page_for_markdown = fake_render
        try:
            diagnostics = []
            results = []
            for title, slug in [
                ("Computer Science BSc", "computer-science-bsc"),
                ("Architecture BA(Hons)", "architecture-ba"),
            ]:
                candidate = detail_candidate(
                    title,
                    f"https://example.edu/courses/{slug}",
                )
                diag = main.CrawlDetailExtractionDiagnostic()
                result = await main.enrich_detail_record_with_scoped_pages(
                    browser_context=object(),
                    record=ExtractedProgram(
                        name=title,
                        url=candidate.url,
                        level="Bachelor's",
                    ),
                    candidate=candidate,
                    detail_title=title,
                    detail_links=[link],
                    extraction_mode="audit",
                    request=request,
                    runtime=None,
                    cache=cache,
                    enrichment_state=state,
                    diagnostic=diag,
                    warnings=[],
                )
                diagnostics.append(diag)
                results.append(result)
        finally:
            main.render_programme_detail_page_for_markdown = original_render

        self.assertEqual(calls["count"], 1)
        self.assertEqual(results[0].entry_ielts, "IELTS 6.0 overall")
        self.assertEqual(results[1].entry_ielts, "IELTS 6.0 overall")
        self.assertIn("96", results[0].ucasEntryRequirements)
        self.assertEqual(results[1].ucasEntryRequirements, "")
        self.assertEqual(diagnostics[0].fieldEnrichmentPagesFetched, 1)
        self.assertEqual(diagnostics[1].fieldEnrichmentPagesFromCache, 1)
        self.assertEqual(diagnostics[1].fieldEnrichmentRulesMatched, 1)

    async def test_failed_enrichment_page_keeps_detail_result(self):
        candidate = detail_candidate(
            "Computer Science BSc",
            "https://example.edu/courses/computer-science-bsc",
        )
        request = CrawlRequest(
            url="https://example.edu/courses",
            extractionMode="audit",
            extract_details=True,
            max_field_enrichment_links_per_programme=1,
            max_total_field_enrichment_pages=1,
        )
        original_render = main.render_programme_detail_page_for_markdown

        async def failing_render(context, url, warnings, expand_accordions=True):
            raise RuntimeError("fixture enrichment render failure")

        main.render_programme_detail_page_for_markdown = failing_render
        try:
            diag = main.CrawlDetailExtractionDiagnostic()
            original = ExtractedProgram(
                name="Computer Science BSc",
                url=candidate.url,
                level="Bachelor's",
                duration="3 years",
            )
            result = await main.enrich_detail_record_with_scoped_pages(
                browser_context=object(),
                record=original,
                candidate=candidate,
                detail_title=original.name,
                detail_links=[{
                    "text": "English language requirements",
                    "href": "https://example.edu/admissions/english-requirements",
                }],
                extraction_mode="audit",
                request=request,
                runtime=None,
                cache={},
                enrichment_state={"pagesFetched": 0},
                diagnostic=diag,
                warnings=[],
            )
        finally:
            main.render_programme_detail_page_for_markdown = original_render

        self.assertEqual(result.name, original.name)
        self.assertEqual(result.duration, "3 years")
        self.assertEqual(diag.fieldEnrichmentPagesFailed, 1)
        self.assertEqual(diag.fieldEnrichmentFieldsFilled, 0)


if __name__ == "__main__":
    unittest.main()
