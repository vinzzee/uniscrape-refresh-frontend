import json
import os
import unittest

from processing.depth1_diagnostics import (
    Depth1Manifest,
    build_candidate_link_diagnostics,
    build_depth1_manifest,
    build_detail_page_record,
    classify_failure_reason,
    compute_aggregate_metrics,
    sanitize_secret_text,
    summarize_pagination_states,
)
from benchmarks.depth1 import select_deterministic_sample_indices
from schemas import (
    CrawlDetailExtractionDiagnostic,
    CrawlDiagnostics,
    CrawlProgrammeCandidate,
    CrawlResponse,
)


class Depth1DiagnosticsTests(unittest.TestCase):
    def test_url_normalization_and_deduplication_diagnostics(self):
        candidates = [
            CrawlProgrammeCandidate(
                name="Computer Science BSc",
                url="https://www.example.edu/courses/computer-science/?utm_source=x#overview",
                source="anchor",
                routeKind="course_detail",
            ),
            CrawlProgrammeCandidate(
                name="Computer Science BSc",
                url="https://example.edu/courses/computer-science",
                source="anchor",
                routeKind="course_detail",
            ),
        ]

        records, summary = build_candidate_link_diagnostics(
            seed_url="https://example.edu/courses",
            candidates=candidates,
        )

        self.assertEqual(summary["canonical_unique_programme_count"], 1)
        self.assertEqual(summary["duplicate_count"], 1)
        self.assertFalse(records[1].accepted)
        self.assertEqual(records[1].rejection_reason, "duplicate_url")

    def test_link_rejection_diagnostics(self):
        _records, summary = build_candidate_link_diagnostics(
            seed_url="https://example.edu/courses",
            candidates=[],
            rejected_links=[
                {
                    "text": "Open days",
                    "href": "https://example.edu/open-days",
                    "score": 0,
                    "reason": "irrelevant route pattern",
                }
            ],
        )

        self.assertEqual(summary["rejected_candidate_count"], 1)
        self.assertEqual(
            summary["counts_by_rejection_reason"]["irrelevant route pattern"],
            1,
        )

    def test_successful_multi_page_discovery_summary(self):
        summary = summarize_pagination_states(
            [
                {
                    "state_index": 0,
                    "url": "https://example.edu/courses",
                    "action_type": "initial",
                    "programme_urls_after": 10,
                    "new_unique_urls": 10,
                },
                {
                    "state_index": 1,
                    "url": "https://example.edu/courses?page=2",
                    "action_type": "next_link",
                    "action_succeeded": True,
                    "programme_urls_before": 10,
                    "programme_urls_after": 18,
                    "new_unique_urls": 8,
                },
            ],
            configured_page_limit=5,
            detected_count=1,
            discovered_count=18,
        )

        self.assertEqual(summary["states_pages_visited"], 2)
        self.assertEqual(summary["successful_actions"], 1)
        self.assertIn("next_link", summary["pagination_mechanisms_detected"])
        self.assertEqual(summary["stop_reason"], "next_control_missing")

    def test_load_more_producing_new_urls(self):
        summary = summarize_pagination_states(
            [
                {
                    "state_index": 0,
                    "url": "https://example.edu/courses",
                    "action_type": "initial",
                    "programme_urls_after": 4,
                    "new_unique_urls": 4,
                },
                {
                    "state_index": 1,
                    "url": "https://example.edu/courses",
                    "action_type": "load_more",
                    "action_succeeded": True,
                    "programme_urls_before": 4,
                    "programme_urls_after": 7,
                    "new_unique_urls": 3,
                },
            ],
        )

        self.assertIn("load_more", summary["pagination_mechanisms_detected"])
        self.assertEqual(summary["unique_urls_added_by_state"][1]["new_unique_urls"], 3)

    def test_pagination_producing_no_new_urls(self):
        summary = summarize_pagination_states(
            [
                {
                    "state_index": 0,
                    "url": "https://example.edu/courses",
                    "action_type": "initial",
                    "programme_urls_after": 4,
                    "new_unique_urls": 4,
                },
                {
                    "state_index": 1,
                    "url": "https://example.edu/courses?page=2",
                    "action_type": "next_link",
                    "action_succeeded": True,
                    "programme_urls_before": 4,
                    "programme_urls_after": 4,
                    "new_unique_urls": 0,
                },
            ],
            detected_count=1,
        )

        self.assertEqual(summary["stop_reason"], "no_new_urls")

    def test_repeated_state_cycle_detection(self):
        summary = summarize_pagination_states(
            [
                {
                    "state_index": 0,
                    "url": "https://example.edu/courses",
                    "action_type": "initial",
                    "programme_urls_after": 4,
                    "new_unique_urls": 4,
                },
                {
                    "state_index": 1,
                    "url": "https://example.edu/courses",
                    "action_type": "next_link",
                    "action_succeeded": True,
                    "programme_urls_before": 4,
                    "programme_urls_after": 4,
                    "new_unique_urls": 0,
                },
            ],
            detected_count=1,
        )

        self.assertTrue(summary["repeated_state_detected"])
        self.assertTrue(summary["pagination_cycle_detected"])
        self.assertEqual(summary["stop_reason"], "pagination_cycle")

    def test_detail_page_timeout_classification(self):
        detail = build_detail_page_record(
            CrawlDetailExtractionDiagnostic(
                candidateName="Broken Course",
                candidateUrl="https://example.edu/courses/broken",
                resolvedUrl="https://example.edu/courses/broken",
                selected=True,
                status="failed",
                statusDetail="render_timed_out",
                errorMessage="Detail render operation timed out.",
            ),
            mode="catalog",
        )

        self.assertEqual(detail.failure_stage, "detail_acquisition")
        self.assertEqual(detail.failure_reason, "render_timeout")

    def test_http_429_classification(self):
        self.assertEqual(
            classify_failure_reason(
                stage="detail_acquisition",
                status_detail="render_failed",
                http_status=429,
                error="Too many requests",
            ),
            "http_429",
        )

    def test_empty_rendered_page_classification(self):
        detail = build_detail_page_record(
            CrawlDetailExtractionDiagnostic(
                candidateName="Empty Course",
                candidateUrl="https://example.edu/courses/empty",
                resolvedUrl="https://example.edu/courses/empty",
                selected=True,
                status="failed",
                statusDetail="markdown_failed",
                errorMessage="Detail markdown was empty or too short.",
            ),
            mode="catalog",
        )

        self.assertEqual(detail.failure_reason, "insufficient_content")
        self.assertFalse(detail.content_usable)

    def test_configured_detail_cap_classification(self):
        detail = build_detail_page_record(
            CrawlDetailExtractionDiagnostic(
                candidateName="Capped Course",
                candidateUrl="https://example.edu/courses/capped",
                resolvedUrl="https://example.edu/courses/capped",
                selected=False,
                status="skipped",
                statusDetail="candidate_not_selected",
                skipReason="max_detail_pages cap (12) reached",
            ),
            mode="catalog",
        )

        self.assertFalse(detail.attempted)
        self.assertEqual(detail.failure_reason, "configured_detail_cap")

    def test_interrupted_run_status(self):
        response = CrawlResponse(
            seedUrl="https://example.edu/courses",
            extractionMode="catalog",
            diagnostics=CrawlDiagnostics(
                completionStatus="partial",
                partialResponse=True,
            ),
            partial=True,
        )

        manifest = build_depth1_manifest(
            response,
            university="Example",
            mode="catalog",
        )

        self.assertEqual(manifest.status, "interrupted")
        self.assertFalse(manifest.depth1_complete)

    def test_zero_denominator_metrics(self):
        metrics = compute_aggregate_metrics(
            reported_program_count=None,
            discovery_summary={"canonical_unique_programme_count": 0},
            detail_processing={"counts": {}},
            field_coverage={},
            llm_usage={},
        )

        self.assertIsNone(metrics["discovery_coverage"])
        self.assertIsNone(metrics["scheduled_detail_coverage"])
        self.assertIsNone(metrics["parse_success_rate"])

    def test_manifest_serialization(self):
        manifest = Depth1Manifest(
            started_at="2026-08-01T00:00:00+00:00",
            seed_url="https://example.edu/courses",
            final_seed_url="https://example.edu/courses",
            university="Example",
            mode="catalog",
            status="completed",
        )

        encoded = json.dumps(manifest.model_dump(mode="json"))
        self.assertIn("depth1-diagnostics-v1", encoded)

    def test_secret_sanitization(self):
        previous = os.environ.get("DEPTH1_TEST_TOKEN")
        os.environ["DEPTH1_TEST_TOKEN"] = "super-secret-token"
        try:
            sanitized = sanitize_secret_text(
                "Authorization: Bearer super-secret-token"
            )
        finally:
            if previous is None:
                os.environ.pop("DEPTH1_TEST_TOKEN", None)
            else:
                os.environ["DEPTH1_TEST_TOKEN"] = previous

        self.assertNotIn("super-secret-token", sanitized)
        self.assertIn("[REDACTED]", sanitized)

    def test_sample_selection_spans_beginning_middle_and_end(self):
        indices = select_deterministic_sample_indices(total=30, limit=5)

        self.assertEqual(indices[0], 0)
        self.assertEqual(indices[-1], 29)
        self.assertIn(14, indices)


if __name__ == "__main__":
    unittest.main()
