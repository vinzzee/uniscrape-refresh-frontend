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
)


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
            "response_contract_audit_v1",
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


if __name__ == "__main__":
    unittest.main()
