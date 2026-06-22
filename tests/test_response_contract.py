import time
import unittest
import inspect
from datetime import datetime, timezone

import main
from schemas import (
    CatalogCourseRow,
    CrawlProgrammeCandidate,
    CrawlResponse,
    ExtractedProgram,
    ExtractResponse,
    RenderLink,
    RenderResponse,
    RenderStats,
)

try:
    from fastapi.testclient import TestClient
except (ImportError, ModuleNotFoundError):
    TestClient = None


def lcca_candidates(count=9):
    fixtures = [
        (
            "BA (Hons) Business Management and Entrepreneurship",
            "ba-hons-business-management-and-entrepreneurship",
        ),
        ("BA (Hons) Fashion", "ba-hons-fashion"),
        (
            "BA (Hons) Fashion Management and Marketing",
            "ba-hons-fashion-management-and-marketing",
        ),
        ("BA (Hons) Graphic Design Degree", "ba-hons-graphic-design"),
        (
            "BA (Hons) Hospitality Management and Leadership",
            "ba-hons-hospitality-management-and-leadership",
        ),
        ("BA (Hons) Computer Games Art", "ba-hons-computer-games-art"),
        (
            "BA (Hons) Computer Games Design",
            "ba-hons-computer-games-design",
        ),
        (
            "Foundation Degree (FdA) Hospitality and Event Management",
            "foundation-degree-fda-hospitality-and-event-management",
        ),
        (
            "Foundation Degree (FdA) Applied Business Management",
            "foundation-degree-fda-applied-business-management",
        ),
    ]
    return [
        CrawlProgrammeCandidate(
            name=name,
            url=f"https://www.lcca.ac.uk/courses/{slug}/",
            level="Bachelors",
            confidence=95,
            candidateKind="programme_detail",
            routeKind="course_detail",
            urlKind="direct",
            finalCandidateEligible=True,
        )
        for name, slug in fixtures[:count]
    ]


class ResponseContractRepairTests(unittest.TestCase):
    def response_meta(self, *, mode, catalog_rows=None, programmes=None):
        return main.build_extraction_response_meta(
            source_seed_url="https://www.lcca.ac.uk/courses/",
            canonical_seed_url="https://www.lcca.ac.uk/courses/",
            extraction_mode=mode,
            extract_details_requested=False,
            debug_requested=True,
            partial=False,
            catalog_rows=catalog_rows or [],
            programmes=programmes or [],
            candidate_count=9,
            started_at=datetime.now(timezone.utc),
            started_monotonic=time.monotonic(),
        )

    def test_patch_marker_identifies_response_contract_repair(self):
        meta = self.response_meta(mode="catalog")
        self.assertEqual(
            meta.backendPatch,
            "backend_response_contract_audit_v2",
        )

    def test_lcca_like_catalog_terminal_fallback_returns_nine_rows(self):
        candidates = lcca_candidates()
        programmes, rows, info = main.apply_terminal_candidate_fallback(
            extract_details=False,
            extraction_mode="catalog",
            extracted_programmes=[],
            extracted_catalog_rows=[],
            candidates=candidates,
            warnings=[],
            normal_extraction_returned_rows=0,
        )
        meta = self.response_meta(mode="catalog", catalog_rows=rows)
        audit = main.build_response_contract_audit(
            route_name="/crawl",
            request_url="https://www.lcca.ac.uk/courses/",
            extraction_mode="catalog",
            debug_requested=True,
            extract_details_requested=False,
            catalog_rows=rows,
            candidates=candidates,
            normal_extraction_attempted=True,
            candidate_fallback_attempted=True,
            candidate_fallback_rows_created=len(rows),
            base_rows_created=len(rows),
            merged_rows_created=len(rows),
            final_output_source=info["finalOutputSource"],
        )
        payload = CrawlResponse(
            extractionMode="catalog",
            catalogRows=rows,
            catalogRowCount=len(rows),
            responseMeta=meta,
            responseAudit=audit,
        ).model_dump()

        self.assertEqual(programmes, [])
        self.assertEqual(len(payload["catalogRows"]), 9)
        self.assertEqual(payload["responseMeta"]["rowCount"], 9)
        self.assertEqual(
            payload["responseAudit"]["catalogRowsBeforeReturn"],
            9,
        )
        self.assertEqual(
            payload["responseAudit"]["finalOutputSource"],
            "terminal_candidate_fallback_rows",
        )

    def test_lcca_like_audit_fallback_serializes_both_spellings(self):
        candidates = lcca_candidates()
        programmes, rows, info = main.apply_terminal_candidate_fallback(
            extract_details=False,
            extraction_mode="audit",
            extracted_programmes=[],
            extracted_catalog_rows=[],
            candidates=candidates,
            warnings=[],
            normal_extraction_returned_rows=0,
        )
        meta = self.response_meta(mode="audit", programmes=programmes)
        audit = main.build_response_contract_audit(
            route_name="/extract",
            request_url="https://www.lcca.ac.uk/courses/",
            extraction_mode="audit",
            debug_requested=True,
            extract_details_requested=False,
            programmes=programmes,
            programs=programmes,
            candidates=candidates,
            normal_extraction_attempted=True,
            candidate_fallback_attempted=True,
            candidate_fallback_rows_created=len(programmes),
            base_rows_created=len(programmes),
            merged_rows_created=len(programmes),
            final_output_source=info["finalOutputSource"],
        )
        payload = ExtractResponse(
            extractionMode="audit",
            programmes=programmes,
            programmeCount=len(programmes),
            programs=programmes,
            programCount=len(programmes),
            responseMeta=meta,
            responseAudit=audit,
        ).model_dump()

        self.assertEqual(rows, [])
        self.assertEqual(len(payload["programmes"]), 9)
        self.assertEqual(payload["programmes"], payload["programs"])
        self.assertEqual(
            payload["programmes"][0]["programName"],
            "BA (Hons) Business Management and Entrepreneurship",
        )
        self.assertEqual(
            payload["programmes"][0]["programmeName"],
            "BA (Hons) Business Management and Entrepreneurship",
        )
        self.assertEqual(
            payload["programmes"][0]["programUrl"],
            (
                "https://www.lcca.ac.uk/courses/"
                "ba-hons-business-management-and-entrepreneurship/"
            ),
        )
        self.assertEqual(
            payload["programmes"][0]["programmeUrl"],
            (
                "https://www.lcca.ac.uk/courses/"
                "ba-hons-business-management-and-entrepreneurship/"
            ),
        )
        self.assertEqual(payload["programmeCount"], payload["programCount"])
        self.assertEqual(payload["responseMeta"]["rowCount"], 9)
        self.assertEqual(
            payload["responseAudit"]["programmesBeforeReturn"],
            9,
        )
        self.assertEqual(
            payload["responseAudit"]["programsBeforeReturn"],
            9,
        )

    def test_normal_rows_are_not_replaced_by_candidate_fallback(self):
        rows = [
            CatalogCourseRow(
                courseName="Existing listing row",
                courseUrl="https://www.lcca.ac.uk/courses/existing/",
            )
        ]
        _programmes, final_rows, info = (
            main.apply_terminal_candidate_fallback(
                extract_details=False,
                extraction_mode="catalog",
                extracted_programmes=[],
                extracted_catalog_rows=rows,
                candidates=lcca_candidates(),
                warnings=[],
                normal_extraction_returned_rows=1,
            )
        )
        self.assertIs(final_rows, rows)
        self.assertEqual(info["candidateFallbackRowsCreated"], 0)
        self.assertEqual(
            info["finalOutputSource"],
            "seed_listing_model_extraction",
        )

    def test_depth_one_catalog_rows_survive_serialization(self):
        base = [
            CatalogCourseRow(
                courseName="Fashion Business BA(Hons)",
                courseUrl="https://www.lcca.ac.uk/courses/fashion-business/",
            )
        ]
        detail = [
            CatalogCourseRow(
                courseName="Fashion Business BA(Hons)",
                courseUrl="https://www.lcca.ac.uk/courses/fashion-business/",
                duration="3 years",
            )
        ]
        merged = main.merge_catalog_row_collections(base, detail)
        payload = CrawlResponse(
            extractionMode="catalog",
            catalogRows=merged,
            catalogRowCount=len(merged),
        ).model_dump()
        self.assertEqual(len(payload["catalogRows"]), 1)
        self.assertEqual(payload["catalogRows"][0]["duration"], "3 years")

    def test_distinct_programme_urls_prevent_substring_title_collapse(self):
        rows = [
            CatalogCourseRow(
                courseName="BA (Hons) Fashion",
                courseUrl="https://www.lcca.ac.uk/courses/ba-hons-fashion/",
            ),
            CatalogCourseRow(
                courseName="BA (Hons) Fashion Management and Marketing",
                courseUrl=(
                    "https://www.lcca.ac.uk/courses/"
                    "ba-hons-fashion-management-and-marketing/"
                ),
            ),
        ]
        merged = main.merge_catalog_row_collections([], rows)
        self.assertEqual(len(merged), 2)

    def test_depth_one_audit_rows_survive_under_both_top_level_fields(self):
        base = [
            ExtractedProgram(
                name="Fashion Business BA(Hons)",
                url="https://www.lcca.ac.uk/courses/fashion-business/",
            )
        ]
        detail = [
            ExtractedProgram(
                name="Fashion Business BA(Hons)",
                url="https://www.lcca.ac.uk/courses/fashion-business/",
                duration="3 years",
            )
        ]
        merged = main.merge_audit_programme_collections(base, detail)
        payload = CrawlResponse(
            extractionMode="audit",
            programmes=merged,
            programmeCount=len(merged),
            programs=merged,
            programCount=len(merged),
        ).model_dump()
        self.assertEqual(payload["programmes"], payload["programs"])
        self.assertEqual(payload["programmes"][0]["duration"], "3 years")

    def test_route_response_models_declare_the_shared_contract(self):
        route_models = {
            "/extract": ExtractResponse,
            "/crawl": CrawlResponse,
        }
        self.assertIn(
            '@app.post("/extract", response_model=ExtractResponse)',
            inspect.getsource(main.extract),
        )
        self.assertIn(
            '"/crawl",',
            inspect.getsource(main.crawl),
        )
        self.assertIn(
            "response_model=CrawlResponse",
            inspect.getsource(main.crawl),
        )
        for model in route_models.values():
            fields = model.model_fields
            self.assertIn("catalogRows", fields)
            self.assertIn("programmes", fields)
            self.assertIn("programs", fields)
            self.assertIn("responseMeta", fields)
            self.assertIn("responseAudit", fields)

    def test_response_audit_count_matches_renderable_rows(self):
        programmes = [
            ExtractedProgram(name=f"Programme {index}")
            for index in range(3)
        ]
        audit = main.build_response_contract_audit(
            route_name="/crawl",
            request_url="https://example.edu/courses/",
            extraction_mode="audit",
            debug_requested=False,
            extract_details_requested=True,
            programmes=programmes,
            programs=programmes,
            merged_rows_created=len(programmes),
            final_output_source="depth_one_detail_merge",
        )
        self.assertEqual(audit.responseMetaRowCount, 3)
        self.assertEqual(audit.programmesBeforeReturn, 3)
        self.assertEqual(audit.programsBeforeReturn, 3)

    def test_no_candidates_and_no_rows_remains_valid_zero_response(self):
        programmes, rows, info = main.apply_terminal_candidate_fallback(
            extract_details=False,
            extraction_mode="audit",
            extracted_programmes=[],
            extracted_catalog_rows=[],
            candidates=[],
            warnings=[],
            normal_extraction_returned_rows=0,
        )
        self.assertEqual(programmes, [])
        self.assertEqual(rows, [])
        self.assertEqual(
            info["finalOutputSource"],
            "seed_listing_model_extraction_empty",
        )

    def test_shared_finalizer_assigns_rows_and_metadata_last(self):
        candidates = lcca_candidates()
        programmes, rows, fields, info = (
            main.finalize_extraction_response(
                route_name="/extract",
                request_url="https://www.lcca.ac.uk/courses/",
                canonical_seed_url="https://www.lcca.ac.uk/courses/",
                extraction_mode="catalog",
                extract_details_requested=False,
                debug_requested=True,
                partial=False,
                extracted_programmes=[],
                extracted_catalog_rows=[],
                candidates=candidates,
                warnings=[],
                started_at=datetime.now(timezone.utc),
                started_monotonic=time.monotonic(),
                normal_extraction_attempted=True,
                normal_rows_before_parsing=0,
                normal_rows_after_parsing=0,
                candidate_discovery_attempted=True,
                candidate_count=len(candidates),
            )
        )
        self.assertEqual(programmes, [])
        self.assertEqual(len(rows), 9)
        self.assertEqual(len(fields["catalogRows"]), 9)
        self.assertEqual(fields["responseMeta"].rowCount, 9)
        self.assertEqual(
            fields["responseAudit"].responseMetaRowCount,
            9,
        )
        self.assertEqual(
            fields["responseAudit"].normalExtractionRowsCreated,
            0,
        )
        self.assertEqual(info["candidateFallbackRowsCreated"], 9)


@unittest.skipUnless(
    TestClient is not None
    and hasattr(main.app, "dependency_overrides"),
    "FastAPI runtime dependencies are not installed",
)
class FastAPISerializedResponseContractTests(unittest.TestCase):
    def setUp(self):
        self.original_api_key = main.OPENROUTER_API_KEY
        self.original_render = main.render
        self.original_catalog_model = main.run_catalog_model_extraction
        self.original_audit_model = main.run_programme_model_extraction
        self.original_crawl = main.crawl
        main.OPENROUTER_API_KEY = "test-openrouter-key"
        main.app.dependency_overrides[main.require_approved_user] = (
            lambda: {
                "user_id": "contract-test@example.com",
                "email": "contract-test@example.com",
                "name": "Contract Test",
                "is_admin": False,
            }
        )
        self.client = TestClient(main.app)

        async def fake_render(_request, authenticated_user=None):
            del authenticated_user
            candidates = lcca_candidates()
            return RenderResponse(
                url="https://www.lcca.ac.uk/courses/",
                html="<main><h1>Courses</h1></main>",
                text="\n".join(candidate.name for candidate in candidates),
                links=[
                    RenderLink(text=candidate.name, href=candidate.url)
                    for candidate in candidates
                ],
                programLinks=[
                    RenderLink(text=candidate.name, href=candidate.url)
                    for candidate in candidates
                ],
                stats=RenderStats(
                    htmlLength=32,
                    textLength=400,
                    linkCount=9,
                    programLinkCount=9,
                    programCardCount=0,
                    capturedApiCount=0,
                    capturedProgramCount=0,
                    paginationPagesFound=0,
                    renderTimeMs=1,
                    finalPageUrl="https://www.lcca.ac.uk/courses/",
                ),
            )

        async def empty_catalog_model(*_args, **_kwargs):
            raise ValueError("Catalog model returned no valid catalog rows.")

        async def empty_audit_model(*_args, **_kwargs):
            raise ValueError("Model returned no valid programs.")

        async def fake_crawl(request, authenticated_user=None):
            del authenticated_user
            candidates = lcca_candidates()
            diagnostics = main.CrawlDiagnostics(
                extractDetailsRequested=True,
                candidateDiscoveryAttempted=True,
                programmeCandidateCount=9,
                finalCandidateCount=9,
                normalExtractionAttempted=True,
                normalExtractionReturnedRows=0,
                baseRowsCreated=9,
                detailExtractionAttempted=True,
                detailPagesPlanned=9,
                detailPagesAttempted=9,
                detailPagesSucceeded=9,
                detailPagesExtracted=9,
                finalRowsReturned=9,
                rowPreservationStatus="complete",
                finalOutputSource="depth_one_detail_merge",
                enrichmentEnabled=False,
                enrichmentSkipped=True,
                enrichmentSkippedReason=(
                    "temporarily_disabled_for_depth_one_stabilization"
                ),
            )
            if request.extractionMode == "catalog":
                rows = [
                    main.catalog_row_from_candidate(candidate)
                    for candidate in candidates
                ]
                for row in rows:
                    row.duration = "3 years"
                return CrawlResponse(
                    extractionMode="catalog",
                    catalogRows=rows,
                    catalogRowCount=len(rows),
                    programmeCandidates=candidates,
                    discoveredProgrammeCount=9,
                    diagnostics=diagnostics,
                )
            programmes = [
                main.audit_programme_from_candidate(candidate)
                for candidate in candidates
            ]
            for programme in programmes:
                programme.duration = "3 years"
            return CrawlResponse(
                extractionMode="audit",
                programmes=programmes,
                programmeCount=len(programmes),
                programs=programmes,
                programCount=len(programmes),
                programmeCandidates=candidates,
                discoveredProgrammeCount=9,
                diagnostics=diagnostics,
            )

        main.render = fake_render
        main.run_catalog_model_extraction = empty_catalog_model
        main.run_programme_model_extraction = empty_audit_model
        main.crawl = fake_crawl

    def tearDown(self):
        main.OPENROUTER_API_KEY = self.original_api_key
        main.render = self.original_render
        main.run_catalog_model_extraction = self.original_catalog_model
        main.run_programme_model_extraction = self.original_audit_model
        main.crawl = self.original_crawl
        main.app.dependency_overrides.clear()

    def post_extract(self, mode, extract_details):
        return self.client.post(
            "/extract",
            json={
                "url": "https://www.lcca.ac.uk/courses/",
                "debug": True,
                "extractionMode": mode,
                "extract_details": extract_details,
                "include_non_award_short_courses": False,
            },
        )

    def assert_serialized_contract(self, payload, mode):
        if mode == "catalog":
            self.assertEqual(len(payload["catalogRows"]), 9)
            actual_count = len(payload["catalogRows"])
        else:
            self.assertEqual(len(payload["programmes"]), 9)
            self.assertEqual(payload["programmes"], payload["programs"])
            actual_count = len(payload["programmes"])
        self.assertEqual(payload["responseMeta"]["rowCount"], actual_count)
        self.assertEqual(
            payload["responseMeta"]["backendPatch"],
            "backend_response_contract_audit_v2",
        )
        self.assertEqual(
            payload["responseAudit"]["responseMetaRowCount"],
            actual_count,
        )

    def test_frontend_extract_route_serializes_depth_off_fallbacks(self):
        for mode in ("catalog", "audit"):
            with self.subTest(mode=mode):
                response = self.post_extract(mode, False)
                self.assertEqual(response.status_code, 200, response.text)
                self.assert_serialized_contract(response.json(), mode)

    def test_frontend_extract_route_serializes_depth_one_rows(self):
        for mode in ("catalog", "audit"):
            with self.subTest(mode=mode):
                response = self.post_extract(mode, True)
                self.assertEqual(response.status_code, 200, response.text)
                payload = response.json()
                self.assert_serialized_contract(payload, mode)
                self.assertEqual(
                    payload["finalOutputSource"],
                    "depth_one_detail_merge",
                )


if __name__ == "__main__":
    unittest.main()
