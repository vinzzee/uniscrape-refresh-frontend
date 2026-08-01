from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from processing.depth1_diagnostics import (
    build_depth1_manifest,
    canonicalize_url,
    combined_summary_markdown,
    utc_now_iso,
    write_manifest_artifacts,
)
from schemas import CrawlRequest


@dataclass(frozen=True)
class BenchmarkSite:
    key: str
    university: str
    locale: str
    seed_url: str
    reported_program_count: Optional[int] = None
    reported_count_source: Optional[str] = None
    reported_count_text: Optional[str] = None


SITES: dict[str, BenchmarkSite] = {
    "uwe_bristol": BenchmarkSite(
        key="uwe_bristol",
        university="UWE Bristol",
        locale="en-GB",
        seed_url="https://courses.uwe.ac.uk/Search",
    ),
    "swansea": BenchmarkSite(
        key="swansea",
        university="Swansea University",
        locale="en-GB",
        seed_url="https://www.swansea.ac.uk/undergraduate/courses/",
    ),
    "uniandes_colombia": BenchmarkSite(
        key="uniandes_colombia",
        university="Universidad de los Andes",
        locale="es-CO",
        seed_url="https://www.uniandes.edu.co/es/oferta-academica/pregrados",
    ),
    "tec_monterrey": BenchmarkSite(
        key="tec_monterrey",
        university="Tecnologico de Monterrey",
        locale="es-MX",
        seed_url="https://tec.mx/es/profesional/oferta-educativa",
    ),
    "monash": BenchmarkSite(
        key="monash",
        university="Monash University",
        locale="en-AU",
        seed_url="https://www.monash.edu/study/courses/find-a-course",
    ),
}


def select_deterministic_sample_indices(total: int, limit: int) -> list[int]:
    if total <= 0 or limit <= 0:
        return []
    if total <= limit:
        return list(range(total))
    if limit == 1:
        return [0]
    indices = {
        round(position * (total - 1) / (limit - 1))
        for position in range(limit)
    }
    probe = 0
    while len(indices) < limit and probe < total:
        indices.add(probe)
        probe += 1
    return sorted(indices)[:limit]


def _candidate_key(candidate: Any) -> str:
    url = (
        getattr(candidate, "resolvedUrl", "")
        or getattr(candidate, "url", "")
        or ""
    )
    return canonicalize_url(url)


def _candidate_is_eligible(main_module: Any, candidate: Any) -> bool:
    try:
        return bool(main_module.is_depth_one_eligible(candidate).eligible)
    except Exception:
        return False


def _build_failure_response(
    *,
    site: BenchmarkSite,
    mode: str,
    started_at: str,
    error: Exception,
) -> SimpleNamespace:
    completed_at = utc_now_iso()
    error_text = str(error)[:500]
    return SimpleNamespace(
        seedUrl=site.seed_url,
        extractionMode=mode,
        catalogRows=[],
        programmes=[],
        programs=[],
        modelUsed="",
        partial=True,
        diagnostics={
            "seedAcquisition": {
                "acquisition_strategy": "playwright",
                "request_started_at": started_at,
                "request_finished_at": completed_at,
                "initial_url": site.seed_url,
                "final_url": None,
                "terminal_outcome": "failed",
                "error": error_text,
            },
            "fatalErrors": [
                {
                    "stage": "benchmark",
                    "url": site.seed_url,
                    "error": error_text,
                }
            ],
            "completionStatus": "failed",
        },
        responseMeta={
            "sourceSeedUrl": site.seed_url,
            "canonicalSeedUrl": site.seed_url,
            "extractionMode": mode,
            "startedAt": started_at,
            "completedAt": completed_at,
        },
        debugProgrammeCandidates=[],
        debugFilteredLinks=[],
        debugRejectedLinks=[],
        debugDetailExtraction=None,
        debugDetailExtractions=[],
    )


async def _run_detail_sample(
    *,
    main_module: Any,
    site: BenchmarkSite,
    discovery_response: Any,
    mode: str,
    selected_candidates: list[Any],
    max_runtime_ms: int,
    max_detail_runtime_ms: int,
    detail_delay_ms: int,
) -> tuple[list[Any], list[Any], Any, list[Any]]:
    if not selected_candidates:
        return [], [], None, []

    request = CrawlRequest(
        url=site.seed_url,
        extractionMode=mode,
        debug=True,
        discover_sources=True,
        extract_details=True,
        max_detail_pages=None,
        detail_delay_ms=detail_delay_ms,
        max_runtime_ms=max_runtime_ms,
        max_detail_runtime_ms=max_detail_runtime_ms,
        include_detail_markdown_debug=False,
    )
    runtime = main_module.CrawlRuntimeBudget(
        max_runtime_ms=request.max_runtime_ms,
        soft_timeout_buffer_ms=request.soft_timeout_buffer_ms,
        max_discovery_runtime_ms=request.max_discovery_runtime_ms,
        max_detail_runtime_ms=request.max_detail_runtime_ms,
        total_runtime_limit_explicit=True,
        detail_runtime_limit_explicit=True,
    )
    context = await main_module._browser.new_context(
        user_agent=main_module.USER_AGENT,
        viewport={"width": 1280, "height": 900},
        java_script_enabled=True,
    )
    try:
        return await main_module.run_capped_detail_extraction(
            context=context,
            candidates=selected_candidates,
            request=request,
            warnings=getattr(discovery_response, "warnings", []),
            runtime=runtime,
            base_programmes=list(getattr(discovery_response, "programmes", []) or []),
            base_catalog_rows=list(getattr(discovery_response, "catalogRows", []) or []),
        )
    finally:
        await context.close()


def _merge_sample_task_diagnostics(
    *,
    main_module: Any,
    all_candidates: list[Any],
    sampled_candidates: list[Any],
    sample_tasks: list[Any],
    mode: str,
) -> list[Any]:
    _selected_tasks, all_tasks = main_module.build_detail_extraction_tasks(
        all_candidates,
        max_detail_pages=None,
        extraction_mode=mode,
    )
    sample_task_by_url = {
        _candidate_key(task): task
        for task in sample_tasks
        if _candidate_key(task)
    }
    sampled_urls = {
        _candidate_key(candidate)
        for candidate in sampled_candidates
        if _candidate_key(candidate)
    }
    merged = []
    for task in all_tasks:
        task_url = canonicalize_url(
            getattr(task, "resolvedUrl", "")
            or getattr(task, "candidateUrl", "")
            or ""
        )
        if task_url in sample_task_by_url:
            sampled_task = sample_task_by_url[task_url]
            sampled_task.taskIndex = task.taskIndex
            merged.append(sampled_task)
            continue
        if task_url and task_url not in sampled_urls and getattr(task, "selected", False):
            task.selected = False
            task.status = "skipped"
            task.statusDetail = "benchmark_sample_excluded"
            task.skipReason = "configured_detail_cap: benchmark detail sample excluded this eligible URL"
            task.detailStatus = "skipped"
            task.detailError = task.skipReason
            task.baseFallbackUsed = True
        merged.append(task)
    return merged


def _attach_detail_results(
    *,
    main_module: Any,
    response: Any,
    all_candidates: list[Any],
    sampled_candidates: list[Any],
    programmes: list[Any],
    catalog_rows: list[Any],
    summary: Any,
    sample_tasks: list[Any],
    mode: str,
) -> None:
    merged_tasks = _merge_sample_task_diagnostics(
        main_module=main_module,
        all_candidates=all_candidates,
        sampled_candidates=sampled_candidates,
        sample_tasks=sample_tasks,
        mode=mode,
    )
    response.debugDetailExtraction = summary
    response.debugDetailExtractions = merged_tasks
    response.programmes = programmes if mode == "audit" else []
    response.programs = response.programmes
    response.programmeCount = len(response.programmes)
    response.programCount = len(response.programmes)
    response.catalogRows = catalog_rows if mode == "catalog" else []
    response.catalogRowCount = len(response.catalogRows)
    diagnostics = getattr(response, "diagnostics", None)
    if diagnostics and summary:
        diagnostics.detailExtractionEnabled = True
        diagnostics.detailExtractionAttempted = True
        diagnostics.detailPagesPlanned = len(sampled_candidates)
        diagnostics.detailPagesSelected = len(sampled_candidates)
        diagnostics.detailPagesAttempted = summary.detailPagesAttempted
        diagnostics.detailPagesSucceeded = summary.detailPagesSucceeded
        diagnostics.detailPagesFailed = summary.detailPagesFailed
        diagnostics.detailPagesSkipped = len(
            [task for task in merged_tasks if getattr(task, "status", "") == "skipped"]
        )
        diagnostics.detailRunMode = (
            "capped"
            if len(sampled_candidates) < len(
                [candidate for candidate in all_candidates if _candidate_is_eligible(main_module, candidate)]
            )
            else "uncapped"
        )
        diagnostics.stoppedByCap = diagnostics.detailRunMode == "capped"
        diagnostics.detailCapApplied = len(sampled_candidates)
        diagnostics.eligibleDetailCandidateCount = len(
            [candidate for candidate in all_candidates if _candidate_is_eligible(main_module, candidate)]
        )
        diagnostics.modelCallsAttempted = summary.modelCallsAttempted
        diagnostics.completionStatus = (
            "partial" if diagnostics.stoppedByCap or summary.detailPagesFailed else "complete"
        )


async def run_site(
    *,
    main_module: Any,
    site: BenchmarkSite,
    mode: str,
    detail_limit: int,
    full: bool,
    output_dir: Path,
    max_runtime_ms: int,
    max_discovery_runtime_ms: int,
    max_detail_runtime_ms: int,
    detail_delay_ms: int,
) -> tuple[Any, Path, Path]:
    started_at = datetime.now(timezone.utc).isoformat()
    try:
        discovery_request = CrawlRequest(
            url=site.seed_url,
            extractionMode=mode,
            debug=True,
            discover_sources=True,
            extract_details=False,
            max_runtime_ms=max_runtime_ms,
            max_discovery_runtime_ms=max_discovery_runtime_ms,
            max_detail_runtime_ms=max_detail_runtime_ms,
            detail_delay_ms=detail_delay_ms,
            include_detail_markdown_debug=False,
        )
        response = await main_module.crawl(
            discovery_request,
            authenticated_user={
                "email": "depth1-benchmark@local",
                "name": "Depth1 Benchmark",
                "is_admin": True,
            },
        )
        candidates = list(getattr(response, "debugProgrammeCandidates", []) or [])
        eligible_candidates = [
            candidate
            for candidate in candidates
            if _candidate_is_eligible(main_module, candidate)
        ]
        if full:
            sample_indices = list(range(len(eligible_candidates)))
        else:
            sample_indices = select_deterministic_sample_indices(
                len(eligible_candidates),
                detail_limit,
            )
        sampled_candidates = [
            eligible_candidates[index]
            for index in sample_indices
            if 0 <= index < len(eligible_candidates)
        ]
        sample_selection = {
            "method": (
                "full eligible detail queue"
                if full
                else "evenly spaced deterministic sample across eligible discovered candidates"
            ),
            "limited": bool(not full and len(sampled_candidates) < len(eligible_candidates)),
            "requested_detail_limit": None if full else detail_limit,
            "eligible_candidate_count": len(eligible_candidates),
            "sample_size": len(sampled_candidates),
            "selected_eligible_indices": sample_indices,
        }
        if sampled_candidates:
            programmes, catalog_rows, summary, sample_tasks = await _run_detail_sample(
                main_module=main_module,
                site=site,
                discovery_response=response,
                mode=mode,
                selected_candidates=sampled_candidates,
                max_runtime_ms=max_runtime_ms,
                max_detail_runtime_ms=max_detail_runtime_ms,
                detail_delay_ms=detail_delay_ms,
            )
            _attach_detail_results(
                main_module=main_module,
                response=response,
                all_candidates=candidates,
                sampled_candidates=sampled_candidates,
                programmes=programmes,
                catalog_rows=catalog_rows,
                summary=summary,
                sample_tasks=sample_tasks,
                mode=mode,
            )
    except Exception as exc:
        response = _build_failure_response(
            site=site,
            mode=mode,
            started_at=started_at,
            error=exc,
        )
        sample_selection = {
            "method": "not run",
            "limited": True,
            "error": str(exc)[:500],
        }

    manifest = build_depth1_manifest(
        response,
        university=site.university,
        locale=site.locale,
        mode=mode,
        reported_program_count=site.reported_program_count,
        reported_count_source=site.reported_count_source,
        reported_count_text=site.reported_count_text,
        started_at=started_at,
        completed_at=utc_now_iso(),
        sample_selection=sample_selection,
    )
    manifest_path, summary_path = write_manifest_artifacts(
        manifest,
        output_root=output_dir,
    )
    return manifest, manifest_path, summary_path


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run opt-in live depth-1 diagnostics benchmarks.",
    )
    parser.add_argument(
        "--site",
        default="all",
        choices=["all", *sorted(SITES)],
        help="Benchmark site key or all.",
    )
    parser.add_argument(
        "--mode",
        default="catalog",
        choices=["catalog", "audit"],
        help="Extraction mode.",
    )
    parser.add_argument(
        "--detail-limit",
        type=int,
        default=12,
        help="Deterministic sample size for detail pages unless --full is used.",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Attempt every eligible discovered detail URL.",
    )
    parser.add_argument(
        "--output-dir",
        default="artifacts/depth1",
        help="Directory where run artifacts are written.",
    )
    parser.add_argument(
        "--max-runtime-ms",
        type=int,
        default=90000,
        help="Per-site crawl runtime budget.",
    )
    parser.add_argument(
        "--max-discovery-runtime-ms",
        type=int,
        default=55000,
        help="Per-site discovery runtime budget.",
    )
    parser.add_argument(
        "--max-detail-runtime-ms",
        type=int,
        default=45000,
        help="Per-operation detail timeout budget.",
    )
    parser.add_argument(
        "--detail-delay-ms",
        type=int,
        default=750,
        help="Delay between detail requests.",
    )
    return parser.parse_args(argv)


async def async_main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    selected_sites = list(SITES.values()) if args.site == "all" else [SITES[args.site]]
    output_dir = Path(args.output_dir)
    try:
        import main as main_module
    except Exception as exc:
        manifests = []
        for site in selected_sites:
            started_at = datetime.now(timezone.utc).isoformat()
            response = _build_failure_response(
                site=site,
                mode=args.mode,
                started_at=started_at,
                error=exc,
            )
            manifest = build_depth1_manifest(
                response,
                university=site.university,
                locale=site.locale,
                mode=args.mode,
                reported_program_count=site.reported_program_count,
                reported_count_source=site.reported_count_source,
                reported_count_text=site.reported_count_text,
                started_at=started_at,
                completed_at=utc_now_iso(),
                sample_selection={
                    "method": "not run",
                    "limited": True,
                    "error": str(exc)[:500],
                },
            )
            manifest_path, summary_path = write_manifest_artifacts(
                manifest,
                output_root=output_dir,
            )
            manifests.append(manifest)
            print(
                f"{site.key}: failed_before_live_run "
                f"manifest={manifest_path} summary={summary_path}"
            )
        if len(manifests) > 1:
            combined_path = output_dir / f"combined_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.md"
            combined_path.parent.mkdir(parents=True, exist_ok=True)
            combined_path.write_text(
                combined_summary_markdown(manifests),
                encoding="utf-8",
            )
            print(f"combined_summary={combined_path}")
        print(f"live_benchmark_unavailable={str(exc)[:500]}")
        return 1

    manifests = []
    try:
        async with main_module.lifespan(main_module.app):
            for site in selected_sites:
                manifest, manifest_path, summary_path = await run_site(
                    main_module=main_module,
                    site=site,
                    mode=args.mode,
                    detail_limit=max(0, int(args.detail_limit)),
                    full=bool(args.full),
                    output_dir=output_dir,
                    max_runtime_ms=int(args.max_runtime_ms),
                    max_discovery_runtime_ms=int(args.max_discovery_runtime_ms),
                    max_detail_runtime_ms=int(args.max_detail_runtime_ms),
                    detail_delay_ms=int(args.detail_delay_ms),
                )
                manifests.append(manifest)
                print(
                    f"{site.key}: {manifest.status} "
                    f"manifest={manifest_path} summary={summary_path}"
                )
    except Exception as exc:
        completed_keys = {manifest.university for manifest in manifests}
        for site in selected_sites:
            if site.university in completed_keys:
                continue
            started_at = datetime.now(timezone.utc).isoformat()
            response = _build_failure_response(
                site=site,
                mode=args.mode,
                started_at=started_at,
                error=exc,
            )
            manifest = build_depth1_manifest(
                response,
                university=site.university,
                locale=site.locale,
                mode=args.mode,
                reported_program_count=site.reported_program_count,
                reported_count_source=site.reported_count_source,
                reported_count_text=site.reported_count_text,
                started_at=started_at,
                completed_at=utc_now_iso(),
                sample_selection={
                    "method": "not run",
                    "limited": True,
                    "error": str(exc)[:500],
                },
            )
            manifest_path, summary_path = write_manifest_artifacts(
                manifest,
                output_root=output_dir,
            )
            manifests.append(manifest)
            print(
                f"{site.key}: failed_before_live_run "
                f"manifest={manifest_path} summary={summary_path}"
            )
        print(f"live_benchmark_unavailable={str(exc)[:500]}")

    if len(manifests) > 1:
        combined_path = output_dir / f"combined_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.md"
        combined_path.parent.mkdir(parents=True, exist_ok=True)
        combined_path.write_text(
            combined_summary_markdown(manifests),
            encoding="utf-8",
        )
        print(f"combined_summary={combined_path}")
    return 0 if all(manifest.status != "failed" for manifest in manifests) else 1


def main(argv: Optional[list[str]] = None) -> int:
    return asyncio.run(async_main(argv))


if __name__ == "__main__":
    raise SystemExit(main())
