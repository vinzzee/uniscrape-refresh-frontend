from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, HttpUrl
from config import (
    CRAWL_DEFAULT_MAX_PAGES,
    CRAWL_HARD_MAX_PAGES,
    CRAWL_DEFAULT_DELAY_MS,
    CRAWL_MIN_DELAY_MS,
    CRAWL_MAX_DELAY_MS,
)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
class RenderRequest(BaseModel):
    url: HttpUrl

class RenderLink(BaseModel):
    text:  str = ""
    href:  str = ""
    title: str = ""

class ProgramCard(BaseModel):
    title:  str = ""
    url:    str = ""
    text:   str = ""
    source: str = ""

class CapturedProgram(BaseModel):
    """A single program record extracted from a captured network response."""
    name:  str = ""
    url:   str = ""
    level: str = ""
    extra: dict = Field(default_factory=dict)

class CapturedApiResponse(BaseModel):
    """A network response that looks like it may contain course/programme data."""
    endpointUrl:    str = ""
    contentType:    str = ""
    score:          int = 0
    bodyPreview:    str = ""          # first 500 chars of raw body
    programs:       List[CapturedProgram] = Field(default_factory=list)
    programCount:   int = 0
    hasStrongSignal: bool = False

class RenderStats(BaseModel):
    htmlLength:           int
    textLength:           int
    linkCount:            int
    programLinkCount:     int
    programCardCount:     int
    capturedApiCount:     int
    capturedProgramCount: int
    paginationPagesFound: int
    renderTimeMs:         int
    snapshotChosen:       str = ""
    initialSnapshotScore: int = 0
    interactedSnapshotScore: int = 0
    finalPageUrl:         str = ""

class RenderResponse(BaseModel):
    url:              str
    html:             str
    text:             str = ""
    links:            List[RenderLink] = Field(default_factory=list)
    programLinks:     List[RenderLink] = Field(default_factory=list)
    programCards:     List[ProgramCard] = Field(default_factory=list)
    capturedApis:     List[CapturedApiResponse] = Field(default_factory=list)
    stats:            RenderStats
    warnings:         List[str] = Field(default_factory=list)
    source:           str = "playwright"

class ExtractRequest(BaseModel):
    url: HttpUrl
    # Deprecated compatibility field. Bearer session auth protects extraction.
    password: Optional[str] = None
    debug: bool = False
    extractionMode: str = "audit"
    extract_details: bool = Field(
        default=False,
        description="If true, discover and extract programme detail pages.",
    )
    max_detail_pages: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "Optional programme detail-page cap. Omit, null, or set to 0 "
            "to attempt every eligible candidate."
        ),
    )
    include_detail_markdown_debug: bool = Field(
        default=False,
        description="If true, include truncated detail markdown previews in debug diagnostics.",
    )
    enrich_detail_fields: bool = True
    include_non_award_short_courses: bool = Field(
        default=False,
        description="If true, allow non-award short courses/workshops in normal depth-1 output.",
    )
    max_field_enrichment_links_per_programme: int = Field(default=2, ge=0, le=5)
    max_total_field_enrichment_pages: int = Field(default=10, ge=0, le=20)
    max_field_enrichment_chars_per_page: int = Field(default=12000, ge=2000, le=20000)
    expand_detail_accordions: bool = True
    expand_enrichment_accordions: bool = True
    use_scoped_enrichment_cache: bool = True
    max_field_enrichment_runtime_ms_per_programme: int = Field(
        default=10000,
        ge=1000,
        le=60000,
    )

class VerifyAccessRequest(BaseModel):
    accessCode: str = ""
    password: str = ""

class VerifyAccessResponse(BaseModel):
    ok: bool = True
    valid: bool = True

class GoogleSignInRequest(BaseModel):
    id_token: str

class SetNameRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)

class AuthStatusResponse(BaseModel):
    status: str
    email: str = ""
    name: str = ""
    is_admin: bool = False
    session_token: str = ""

class PendingUserOut(BaseModel):
    email: str
    requested_at: str

class ApprovedUserOut(BaseModel):
    email: str
    name: str
    approved_at: str
    is_admin: bool = False

class ApprovalActionRequest(BaseModel):
    email: str

class ExtractedProgram(BaseModel):
    # Source-specific connectors may attach traceable fields without adding
    # those fields to the universal programme schema.
    model_config = ConfigDict(extra="allow")

    name: str = ""
    url: str = ""
    programName: str = ""
    programmeName: str = ""
    universityName: str = ""
    programUrl: str = ""
    programmeUrl: str = ""
    level: str = ""
    department: str = ""
    faculty: str = ""
    location: str = ""
    mode: str = ""
    duration: str = ""
    language_of_instruction: str = ""
    description: str = ""
    intake_dates: str = ""
    application_deadline: str = ""
    fee_international: str = ""
    fee_domestic: str = ""
    fee_eu: str = ""
    fee_state: str = ""
    fee_out_of_state: str = ""
    fee_per: str = ""
    currency: str = ""
    financial_aid: str = ""
    scholarship: str = ""
    scholarship_details: str = ""
    accreditation: str = ""
    entry_requirements_general: str = ""
    entry_requirements_international: str = ""
    entry_alevel: str = ""
    entry_ib: str = ""
    entry_gpa: str = ""
    entry_sat: str = ""
    entry_act: str = ""
    entry_ielts: str = ""
    entry_toefl: str = ""
    entry_pte: str = ""
    entry_duolingo: str = ""
    entry_cambridge: str = ""
    entry_other_english: str = ""
    ucasEntryRequirements: str = ""
    entry_gre: str = ""
    entry_gmat: str = ""
    entry_work_experience: str = ""
    rec_letter: str = ""
    personal_statement: str = ""
    portfolio: str = ""
    interview: str = ""
    narrow_subject: str = ""
    broad_subject: str = ""
    fees: str = ""
    entryRequirements: str = ""
    englishRequirements: str = ""
class CatalogCourseRow(BaseModel):
    # UCAS-specific deterministic fields are intentionally carried as extras.
    # Generic catalog rows therefore retain their existing serialized shape.
    model_config = ConfigDict(extra="allow")

    courseName: str = ""
    universityName: str = ""
    courseUrl: str = ""
    levelOfStudy: str = ""
    credits: str = ""
    creditsUnit: str = ""
    duration: str = ""
    fees: str = ""
    location: str = ""
    language: str = ""
    modeOfStudy: str = ""
    ucasEntryRequirements: str = ""


class ExtractionResponseMeta(BaseModel):
    routeName: Optional[str] = None
    handlerName: Optional[str] = None
    sourceSeedUrl: Optional[str] = None
    canonicalSeedUrl: Optional[str] = None
    extractionMode: Optional[str] = None
    extractDetailsRequested: Optional[bool] = None
    debugRequested: Optional[bool] = None
    partial: Optional[bool] = None
    rowCount: Optional[int] = None
    catalogRowCount: Optional[int] = None
    programmeCount: Optional[int] = None
    candidateCount: Optional[int] = None
    startedAt: Optional[str] = None
    completedAt: Optional[str] = None
    runtimeMs: Optional[int] = None
    backendPatch: Optional[str] = None


class ResponseContractAudit(BaseModel):
    routeName: str = ""
    requestUrl: str = ""
    extractionMode: str = "audit"
    debugRequested: bool = False
    extractDetailsRequested: bool = False
    candidateDiscoveryAttempted: bool = False
    programmeCandidatesFound: int = 0
    finalCandidatesFound: int = 0
    normalExtractionAttempted: bool = False
    normalExtractionRowsBeforeParsing: int = 0
    normalExtractionRowsAfterParsing: int = 0
    normalExtractionRowsCreated: int = 0
    candidateFallbackAttempted: bool = False
    candidateFallbackRowsCreated: int = 0
    baseRowsCreated: int = 0
    detailPagesPlanned: int = 0
    detailPagesAttempted: int = 0
    detailPagesSucceeded: int = 0
    detailRowsCreated: int = 0
    mergedRowsCreated: int = 0
    baseFallbackRowsUsed: int = 0
    catalogRowsBeforeReturn: int = 0
    programmesBeforeReturn: int = 0
    programsBeforeReturn: int = 0
    responseMetaRowCount: int = 0
    finalOutputSource: str = ""


class ExtractResponse(BaseModel):
    # Allows isolated source connectors to return their own diagnostics while
    # leaving the universal response fields and non-source routes unchanged.
    model_config = ConfigDict(extra="allow")

    programs: List[ExtractedProgram] = Field(default_factory=list)
    programCount: int = 0
    programmes: List[ExtractedProgram] = Field(default_factory=list)
    programmeCount: int = 0
    extractionMode: str = "audit"
    catalogRows: List[CatalogCourseRow] = Field(default_factory=list)
    catalogRowCount: int = 0
    markdown: str = ""
    renderStats: Optional[RenderStats] = None
    warnings: List[str] = Field(default_factory=list)
    modelUsed: str = ""
    source: str = ""
    debug: bool = False
    pageType: str = "unknown"
    preparserRan: bool = False
    markdownCharsBeforePreparser: int = 0
    markdownCharsAfterPreparser: int = 0
    markdownCharsAfterCompaction: int = 0
    debugMarkdownCompaction: dict = Field(default_factory=dict)
    debugPipelineFingerprints: dict = Field(default_factory=dict)
    debugExtractionMode: dict = Field(default_factory=dict)
    debugCatalogExtraction: dict = Field(default_factory=dict)
    depthOneSummary: Optional[dict] = None
    responseMeta: Optional[ExtractionResponseMeta] = None
    responseAudit: Optional[ResponseContractAudit] = None
    debugRowContract: Optional[ResponseContractAudit] = None
    partial: bool = False
    normalExtractionAttempted: bool = False
    normalExtractionReturnedRows: int = 0
    candidateFallbackRowsCreated: int = 0
    candidateDiscoveryOnly: bool = False
    finalOutputSource: str = ""

class CrawlRequest(BaseModel):
    url: HttpUrl
    # Deprecated compatibility field. Bearer session auth protects extraction.
    password: Optional[str] = None
    extractionMode: str = "audit"
    max_pages: int = Field(
        default=CRAWL_DEFAULT_MAX_PAGES,
        ge=1,
        le=CRAWL_HARD_MAX_PAGES,
    )
    delay_ms: int = Field(
        default=CRAWL_DEFAULT_DELAY_MS,
        ge=CRAWL_MIN_DELAY_MS,
        le=CRAWL_MAX_DELAY_MS,
    )
    debug: bool = True
    discover_sources: bool = Field(
        default=False,
        description="If true, perform shallow source-page discovery from the seed URL before/alongside candidate discovery.",
    )
    source_discovery_depth: int = Field(
        default=1,
        ge=0,
        le=1,
        description="Phase 1.3 supports only shallow depth 0-1 discovery.",
    )
    max_source_pages: int = Field(
        default=5,
        ge=1,
        le=10,
        description="Maximum number of discovered source pages to render/analyse.",
    )
    max_source_links: int = Field(
        default=80,
        ge=10,
        le=200,
        description="Maximum number of seed-page internal links to score as possible source pages.",
    )
    expand_next_sources: bool = Field(
        default=True,
        description="If true and source discovery finds no programme candidates, analyse a bounded second wave of next-source pages.",
    )
    max_source_expansion_pages: int = Field(
        default=6,
        ge=0,
        le=12,
        description="Maximum number of second-hop next-source pages to analyse.",
    )
    max_total_source_pages: int = Field(
        default=12,
        ge=1,
        le=20,
        description="Maximum total source/next-source pages analysed across all source discovery waves.",
    )
    extract_details: bool = Field(
        default=False,
        description="If true, run detail-page rendering and model extraction for ready programme candidates.",
    )
    max_detail_pages: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "Optional ready-candidate cap. Omit, null, or set to 0 for "
            "an uncapped detail run."
        ),
    )
    detail_delay_ms: int = Field(
        default=750,
        ge=0,
        le=5000,
        description="Delay between detail-page extraction requests.",
    )
    include_detail_markdown_debug: bool = Field(
        default=False,
        description="If true, include truncated markdown previews for each detail page in debug output.",
    )
    enrich_detail_fields: bool = True
    include_non_award_short_courses: bool = Field(
        default=False,
        description="If true, allow non-award short courses/workshops in normal depth-1 output.",
    )
    max_field_enrichment_links_per_programme: int = Field(default=2, ge=0, le=5)
    max_total_field_enrichment_pages: int = Field(default=10, ge=0, le=20)
    max_field_enrichment_chars_per_page: int = Field(default=12000, ge=2000, le=20000)
    expand_detail_accordions: bool = True
    expand_enrichment_accordions: bool = True
    use_scoped_enrichment_cache: bool = True
    max_field_enrichment_runtime_ms_per_programme: int = Field(
        default=10000,
        ge=1000,
        le=60000,
        description="Legacy compatibility field; enrichment pages are protected by per-operation timeouts rather than a phase skip budget.",
    )
    max_runtime_ms: int = Field(
        default=90000,
        ge=15000,
        le=240000,
        description="Maximum total runtime budget for /crawl before returning partial results.",
    )
    soft_timeout_buffer_ms: int = Field(
        default=12000,
        ge=3000,
        le=30000,
        description="Safety buffer before max_runtime_ms where expensive new stages should stop.",
    )
    max_discovery_runtime_ms: int = Field(
        default=55000,
        ge=10000,
        le=180000,
        description="Maximum runtime budget for optional discovery/source expansion. It does not skip requested detail extraction.",
    )
    max_detail_runtime_ms: int = Field(
        default=45000,
        ge=5000,
        le=180000,
        description="Per-operation timeout ceiling for Phase 2 detail/enrichment work; it does not cap the whole phase.",
    )
    max_model_calls_per_request: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "Legacy compatibility field. It does not cap detail extraction; "
            "max_detail_pages controls an optional candidate cap."
        ),
    )
    return_partial_on_timeout: bool = Field(
        default=True,
        description="If true, return partial crawl results instead of raising when runtime budget is reached.",
    )
    fail_fast_on_seed_timeout: bool = Field(
        default=False,
        description="If false, seed render/navigation timeout should return partial diagnostics where possible instead of hard failing.",
    )
    compact_debug_on_partial: bool = Field(
        default=True,
        description="If true, truncate large debug arrays when returning a partial/runtime-limited response.",
    )
    replay_search_apis: bool = Field(
        default=True,
        description="If true, deterministically discover and replay programme/course search API URLs from analysed source pages.",
    )
    max_replayed_search_api_urls: int = Field(
        default=8,
        ge=0,
        le=30,
        description="Maximum derived search API URLs to replay across each analysed source page.",
    )
    max_replayed_search_pages: int = Field(
        default=2,
        ge=1,
        le=5,
        description="Maximum result pages/start ranks to replay for each discovered search API template.",
    )
    search_api_num_ranks: int = Field(
        default=12,
        ge=5,
        le=50,
        description="num_ranks/page size used when deriving deterministic search API replay URLs.",
    )
    inspect_listing_scripts_for_search_apis: bool = Field(
        default=True,
        description="If true, inspect bounded listing/search script bundles for search API URL templates without executing them.",
    )
    max_listing_scripts_to_inspect: int = Field(
        default=3,
        ge=0,
        le=8,
        description="Maximum loaded script bundle URLs to fetch and inspect for search API templates per source page.",
    )


class UcasJobCreateRequest(BaseModel):
    url: HttpUrl
    autostart: bool = Field(
        default=True,
        description="If true, start the slow UCAS background job immediately.",
    )


class UcasJobStatusResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    job_id: str
    seed_url: str
    normalized_seed_url: str = ""
    status: str = "queued"
    phase: str = "listing"
    created_at: str = ""
    updated_at: str = ""
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    expected_result_count: Optional[int] = None
    expected_total_pages: Optional[int] = None
    listing_pages_attempted: int = 0
    listing_pages_fetched: int = 0
    listing_pages_completed: int = 0
    current_listing_page: int = 1
    current_listing_url: str = ""
    next_listing_url: str = ""
    listing_queue_size: int = 0
    listing_queue: List[str] = Field(default_factory=list)
    completed_listing_urls: List[str] = Field(default_factory=list)
    rows_collected: int = 0
    unique_course_urls: int = 0
    fee_queue_size: int = 0
    current_fee_url: str = ""
    fee_attempted_count: int = 0
    fee_completed_count: int = 0
    fee_failed_count: int = 0
    fee_remaining_count: int = 0
    fee_skipped_count: int = 0
    rate_limited_count: int = 0
    last_rate_limit_url: str = ""
    last_rate_limit_status: Optional[int] = None
    last_rate_limit_at: Optional[str] = None
    next_retry_at: Optional[str] = None
    last_successful_request_at: Optional[str] = None
    warnings: List[str] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)
    diagnostics: dict = Field(default_factory=dict)


class UcasJobResultsResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    job_id: str
    status: str
    phase: str
    seedUrl: str = ""
    extractionMode: str = "catalog"
    catalogRows: List[CatalogCourseRow] = Field(default_factory=list)
    catalogRowCount: int = 0
    programmes: List[ExtractedProgram] = Field(default_factory=list)
    programmeCount: int = 0
    programs: List[ExtractedProgram] = Field(default_factory=list)
    programCount: int = 0
    warnings: List[str] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)
    source: str = "ucas static deterministic background job"
    partial: bool = True
    ucasMode: bool = True
    ucasDetected: bool = True
    ucasComplete: bool = False
    staticOnly: bool = True
    llmUsed: bool = False
    playwrightUsed: bool = False
    ucasDiagnostics: dict = Field(default_factory=dict)


class CrawlSearchFormDiagnostic(BaseModel):
    action: str = ""
    method: str = ""
    id: str = ""
    className: str = ""
    text: str = ""
    inputs: List[dict] = Field(default_factory=list)
    selects: List[dict] = Field(default_factory=list)
    buttons: List[dict] = Field(default_factory=list)
class CrawlInputDiagnostic(BaseModel):
    tag: str = ""
    type: str = ""
    name: str = ""
    id: str = ""
    placeholder: str = ""
    value: str = ""
    ariaLabel: str = ""
    text: str = ""
class CrawlButtonDiagnostic(BaseModel):
    tag: str = ""
    type: str = ""
    text: str = ""
    ariaLabel: str = ""
    id: str = ""
    className: str = ""
class CrawlApiDiagnostic(BaseModel):
    url: str = ""
    contentType: str = ""
    score: int = 0
    hasStrongSignal: bool = False
    programCount: int = 0
    bodyPreview: str = ""
class CrawlEmbeddedJsonDiagnostic(BaseModel):
    source: str = ""
    keyHint: str = ""
    textPreview: str = ""
    score: int = 0
class CrawlProgrammeTextBlockDiagnostic(BaseModel):
    text: str = ""
    tag: str = ""
    className: str = ""
    id: str = ""
    score: int = 0
    nearbyHref: str = ""
class CrawlProgrammeCandidate(BaseModel):
    """
    A likely programme record or programme detail URL discovered before extraction.

    This is not a final extracted programme.
    It is a candidate to be visited or used in later phases.
    """
    name: str = ""
    url: str = ""
    level: str = ""
    source: str = ""
    sourceUrl: str = ""
    confidence: int = 0
    discoveryConfidence: int = 0
    programmeConfidence: int = 0
    rejectionConfidence: int = 0
    selectedForDetailExtraction: bool = False
    finalCandidateEligible: bool = False
    rejected: bool = False
    rejectionCategory: str = ""
    rejectionReason: str = ""
    skipReason: str = ""
    reasons: List[str] = Field(default_factory=list)
    raw: dict = Field(default_factory=dict)
    candidateKind: str = ""
    routeKind: str = ""
    resolvedUrl: str = ""
    urlKind: str = ""
    qualityFlags: List[str] = Field(default_factory=list)
class CrawlNextSourceCandidate(BaseModel):
    """
    A discovered page that may lead to programme candidates but is not itself
    a programme detail page.
    """
    url: str = ""
    text: str = ""
    sourceKind: str = ""
    score: int = 0
    reasons: List[str] = Field(default_factory=list)
    sourceUrl: str = ""
    discoveredFrom: str = ""
class CrawlSupportSourceCandidate(BaseModel):
    """
    A page likely useful later for enrichment, not for programme detail crawling.
    Examples: fees, funding, English requirements, entry requirements.
    """
    url: str = ""
    text: str = ""
    supportKind: str = ""
    score: int = 0
    reasons: List[str] = Field(default_factory=list)
    sourceUrl: str = ""
class CrawlSourcePageCandidate(BaseModel):
    """
    A page likely to contain or lead to programme candidates.
    This is not a programme detail page.
    """
    url: str = ""
    text: str = ""
    pageTypeHint: str = ""
    sourceKind: str = ""
    score: int = 0
    reasons: List[str] = Field(default_factory=list)
    analysed: bool = False
    discoveredProgrammeCandidateCount: int = 0
    discoveredAnchorCandidateCount: int = 0
    discoveredApiCandidateCount: int = 0
    discoveredApiListingCandidateCount: int = 0
    apiListingExtractionAttempted: bool = False
    apiListingExtractionWarnings: List[str] = Field(default_factory=list)
    searchApiReplayAttempted: bool = False
    searchApiReplayUrlCount: int = 0
    searchApiReplayCandidateCount: int = 0
    searchApiReplayWarnings: List[str] = Field(default_factory=list)
    discoveryMode: str = ""
    warnings: List[str] = Field(default_factory=list)
    analysisWave: int = 0
class CrawlSourceDiscoverySummary(BaseModel):
    enabled: bool = False
    seedLooksProgrammeBearing: bool = False
    seedProgrammeCandidateCount: int = 0
    sourceLinksScored: int = 0
    sourcePagesAnalysed: int = 0
    bestSourceUrl: str = ""
    bestSourceScore: int = 0
    bestSourceProgrammeCandidateCount: int = 0
    sourceExpansionEnabled: bool = False
    sourceExpansionDepthUsed: int = 0
    secondWaveSourcePagesAnalysed: int = 0
    secondWaveBestSourceUrl: str = ""
    secondWaveBestCandidateCount: int = 0
    totalAnalysedSourcePages: int = 0
class CrawlDiagnostics(BaseModel):
    jobId: str = ""
    sourceType: str = "generic"
    status: str = ""
    phase: str = ""
    phaseTransitions: List[dict] = Field(default_factory=list)
    seedPageType: str = ""
    seedPageTypeReason: str = ""
    seedPageClassifierConfidence: int = 0
    pageTypeClassifierSignals: List[str] = Field(default_factory=list)
    directDetailMode: bool = False
    listingRequired: bool = True
    listingQueueLength: int = 0
    paginationQueueLength: int = 0
    detailQueueLength: int = 0
    enrichmentQueueLength: int = 0
    queueCounts: dict = Field(default_factory=dict)
    listingCandidatesFound: int = 0
    finalCandidatesFound: int = 0
    paginationDetected: int = 0
    paginationFollowed: int = 0
    paginationSkipped: int = 0
    detailPagesQueued: int = 0
    detailPagesFetched: int = 0
    enrichmentPagesQueued: int = 0
    enrichmentPagesFetched: int = 0
    rowRejectionReasons: dict = Field(default_factory=dict)
    universalComplete: bool = False
    partial: bool = False
    completionStatus: str = "unknown"
    completionReasons: List[str] = Field(default_factory=list)
    expectedRows: Optional[int] = None
    rowsOutput: int = 0
    listingPagesFetched: int = 0
    fieldsCoverage: dict = Field(default_factory=dict)
    missingCriticalFields: List[str] = Field(default_factory=list)
    stoppedByRuntimeBudget: bool = False
    stoppedByCap: bool = False
    blockedOrErrorPages: List[dict] = Field(default_factory=list)
    requestPacing: dict = Field(default_factory=dict)
    sourceProvenanceSummary: dict = Field(default_factory=dict)
    universalJob: dict = Field(default_factory=dict)
    extractDetailsRequested: bool = False
    normalExtractionAttempted: bool = False
    normalExtractionSucceeded: bool = False
    normalExtractionReturnedRows: int = 0
    candidateFallbackRowsCreated: int = 0
    candidateDiscoveryAttempted: bool = False
    candidateDiscoveryOnly: bool = False
    detailExtractionAttempted: bool = False
    finalOutputSource: str = ""
    rootPageType: str = ""
    pageType: str = ""
    rawMarkdownChars: int = 0
    compactedMarkdownChars: int = 0
    compactionStrategy: str = ""
    chunkCount: int = 0
    candidatesBeforeCompaction: int = 0
    candidatesAfterFullPageDiscovery: int = 0
    candidatesLostToCompaction: int = 0
    nonAwardShortCourseRejectedCount: int = 0
    discoveryMode: str = ""
    candidateLinksFound: int = 0
    linksAfterFiltering: int = 0
    linksSkippedScore: int = 0
    linksSkippedDomain: int = 0
    linksSkippedPattern: int = 0
    linksSkippedDuplicate: int = 0
    searchFormCount: int = 0
    searchInputCount: int = 0
    filterSelectCount: int = 0
    buttonCount: int = 0
    capturedApiCount: int = 0
    capturedApiStrongCount: int = 0
    embeddedJsonHintCount: int = 0
    programmeTextBlockCount: int = 0
    programmeCandidateCount: int = 0
    programmeCandidatesFromAnchors: int = 0
    programmeCandidatesFromApis: int = 0
    programmeCandidatesFromTextBlocks: int = 0
    programmeCandidatesDeduped: int = 0
    finalProgrammeCandidatesFromAnchors: int = 0
    finalProgrammeCandidatesFromApis: int = 0
    finalProgrammeCandidatesFromTextBlocks: int = 0
    finalProgrammeCandidatesFromDiscoveredSources: int = 0
    programmeCandidatesWithDirectProgrammeUrls: int = 0
    programmeCandidatesWithApiRecords: int = 0
    programmeCandidatesWithRedirectUrls: int = 0
    programmeCandidatesWithResolvedUrls: int = 0
    programmeCandidatesWithSubjectUrls: int = 0
    programmeCandidatesWithSupportUrls: int = 0
    programmeCandidatesWithMediaUrls: int = 0
    programmeCandidatesWithNewsUrls: int = 0
    programmeCandidatesWithSuspiciousUrls: int = 0
    programmeCandidatesReadyForPhase2: int = 0
    programmeCandidatesNeedingReview: int = 0
    discoveredProgrammeCount: int = 0
    debugProgrammeCandidateCount: int = 0
    phase1CandidateCount: int = 0
    uniqueProgrammeUrls: int = 0
    uniqueProgrammeNames: int = 0
    academicYearVariantCount: int = 0
    campusVariantCount: int = 0
    finalCandidateCount: int = 0
    detailExtractionEnabled: bool = False
    detailRunMode: str = "uncapped"
    detailCapRequested: Optional[int] = None
    detailCapApplied: Optional[int] = None
    requestMaxRuntimeMs: Optional[int] = None
    requestMaxDetailRuntimeMs: Optional[int] = None
    modelCallCapRequested: Optional[int] = None
    modelCallCapApplied: Optional[int] = None
    detailStopReason: str = ""
    detailStopSource: str = ""
    eligibleDetailCandidateCount: int = 0
    baseRowsCreated: int = 0
    baseFallbackRowsUsed: int = 0
    finalRowsReturned: int = 0
    rowsDroppedAfterCandidateDiscovery: int = 0
    rowDropReasons: dict = Field(default_factory=dict)
    rowPreservationStatus: str = "not_requested"
    detailReadyCandidatesAvailable: int = 0
    detailPagesPlanned: int = 0
    detailPagesSelected: int = 0
    detailPagesAttempted: int = 0
    detailPagesSucceeded: int = 0
    detailPagesExtracted: int = 0
    detailPagesSkipped: int = 0
    detailPagesFailed: int = 0
    detailSkippedReasons: dict = Field(default_factory=dict)
    detailCompletionStatus: str = "not_requested"
    depthOneStatus: str = "not_requested"
    depthOneStatusReason: str = ""
    depthOneReady: bool = False
    enrichmentEnabled: bool = False
    enrichmentSkipped: bool = False
    enrichmentSkippedReason: str = ""
    enrichmentPagesPlanned: int = 0
    enrichmentPagesRendered: int = 0
    enrichmentPagesParsed: int = 0
    enrichmentPagesSkipped: List[dict] = Field(default_factory=list)
    enrichmentCompletionStatus: str = "not_applicable"
    enrichmentCandidatesFound: int = 0
    enrichmentCandidatesAccepted: int = 0
    enrichmentCandidatesRejected: int = 0
    enrichmentCandidateTypes: dict = Field(default_factory=dict)
    enrichmentRejectReasons: dict = Field(default_factory=dict)
    enrichmentConfidence: List[dict] = Field(default_factory=list)
    enrichmentSelectionReasons: List[dict] = Field(default_factory=list)
    enrichmentRulesExtracted: int = 0
    enrichmentRulesMatched: int = 0
    enrichmentFieldsFilled: int = 0
    detailTotalRenderTimeMs: int = 0
    detailTotalMarkdownChars: int = 0
    detailTotalTaskElapsedMs: int = 0
    detailTotalRenderElapsedMs: int = 0
    detailTotalAccordionExpansionElapsedMs: int = 0
    detailTotalModelElapsedMs: int = 0
    detailTotalParseElapsedMs: int = 0
    detailTotalCompactionElapsedMs: int = 0
    detailTotalFieldEnrichmentElapsedMs: int = 0
    detailTotalFieldEnrichmentModelElapsedMs: int = 0
    runtimeElapsedMs: int = 0
    runtimeRemainingMs: int = 0
    runtimeSoftStopTriggered: bool = False
    runtimeHardStopTriggered: bool = False
    runtimeLimitReached: bool = False
    runtimeStoppedExecution: bool = False
    runtimeReachedAfterCompletion: bool = False
    completionWasAffectedByRuntime: bool = False
    runtimeStopReason: str = ""
    partialResponse: bool = False
    partialReason: str = ""
    stoppedStage: str = ""
    modelCallsAttempted: int = 0
    modelCallsSkippedBudget: int = 0
    apiListingCandidateExtractionAttempted: bool = False
    apiListingCandidateCount: int = 0
    apiListingRecordsScanned: int = 0
    apiListingRecordsRejected: int = 0
    apiListingSourcesScanned: int = 0
    apiListingStrongSourcesScanned: int = 0
    embeddedStateCandidateCount: int = 0
    capturedApiCandidateCount: int = 0
    listingStateCandidateCount: int = 0
    apiListingCandidateExtractionMs: int = 0
    searchApiReplayEnabled: bool = False
    searchApiReplayAttempted: bool = False
    searchApiTemplatesDiscovered: int = 0
    searchApiUrlsReplayed: int = 0
    searchApiReplaySucceeded: int = 0
    searchApiReplayFailed: int = 0
    searchApiReplayCandidateCount: int = 0
    searchApiReplayRecordsScanned: int = 0
    searchApiReplayRecordsRejected: int = 0
    searchApiReplayMs: int = 0
    sourceDiscoveryEnabled: bool = False
    sourceLinksScored: int = 0
    sourcePagesAnalysed: int = 0
    sourcePagesWithCandidates: int = 0
    sourceDiscoveryBestCandidateCount: int = 0
    nextSourceCandidateCount: int = 0
    supportSourceCandidateCount: int = 0
    programmeCandidatesFromDiscoveredSources: int = 0
    nextSourceCandidatesFromDiscoveredSources: int = 0
    supportCandidatesFromDiscoveredSources: int = 0
    sourceExpansionEnabled: bool = False
    sourceExpansionDepthUsed: int = 0
    secondWaveSourcePagesAnalysed: int = 0
    secondWaveSourcePagesWithCandidates: int = 0
    programmeCandidatesFromSecondWave: int = 0
    nextSourceCandidatesAfterExpansion: int = 0
    totalSeedRenderTimeMs: int = 0
    seedAcquisition: dict = Field(default_factory=dict)
    paginationStates: List[dict] = Field(default_factory=list)
    paginationSummary: dict = Field(default_factory=dict)
    configuredPaginationPageLimit: Optional[int] = None
    depth1DiagnosticLimitations: List[str] = Field(default_factory=list)
    fatalErrors: List[dict] = Field(default_factory=list)
    recoverableErrors: List[dict] = Field(default_factory=list)
    detailPageCrashCount: int = 0
    detailRenderTimeoutCount: int = 0
    detailModelFailureCount: int = 0
    detailJsonParseFailureCount: int = 0
    browserRestartCount: int = 0
    detailRetriesAttempted: int = 0
    detailRetriesSucceeded: int = 0
    failedStage: str = ""
    failedTaskUrl: str = ""
class CrawlProgrammeCandidateQualitySummary(BaseModel):
    total: int = 0
    readyForPhase2: int = 0
    needsReview: int = 0
    fromAnchors: int = 0
    fromApis: int = 0
    fromTextBlocks: int = 0
    fromDiscoveredSources: int = 0
    directProgrammeUrls: int = 0
    apiProgrammeRecords: int = 0
    redirectUrls: int = 0
    resolvedUrls: int = 0
    subjectUrlLeaks: int = 0
    supportUrlLeaks: int = 0
    mediaUrlLeaks: int = 0
    newsUrlLeaks: int = 0
    suspiciousUrls: int = 0
    examplesNeedingReview: List[dict] = Field(default_factory=list)
class DepthOneEligibilityResult(BaseModel):
    eligible: bool = False
    skipReason: str = ""
    qualityFlags: List[str] = Field(default_factory=list)
    needsReview: bool = False
    eligibilityScore: int = 0
    consistencyScore: int = 0
    consistencyReason: str = ""
class ScopedEnrichmentRule(BaseModel):
    fieldName: str = ""
    value: str = ""
    normalizedValue: str = ""
    sourceUrl: str = ""
    sourcePageType: str = ""
    sourceTextSnippet: str = ""
    confidence: int = 0
    scope: dict = Field(default_factory=dict)
    matchReason: str = ""
    isUniversal: bool = False
    needsReview: bool = False
class CanonicalEnrichmentUrl(BaseModel):
    originalUrl: str = ""
    canonicalUrl: str = ""
    canonicalUrlWithoutHash: str = ""
    hash: str = ""
    queryParamsPreserved: List[str] = Field(default_factory=list)
    queryParamsDropped: List[str] = Field(default_factory=list)
    host: str = ""
    path: str = ""
    pageTypeHint: str = ""
class CrawlDetailExtractionDiagnostic(BaseModel):
    taskIndex: int = 0
    candidateName: str = ""
    candidateLevel: str = ""
    candidateUrl: str = ""
    resolvedUrl: str = ""
    sourceUrl: str = ""
    source: str = ""
    sourceUsed: str = ""
    candidateKind: str = ""
    routeKind: str = ""
    extractionMode: str = "audit"
    selected: bool = False
    skipReason: str = ""
    qualityFlags: List[str] = Field(default_factory=list)
    needsReview: bool = False
    eligibilityScore: int = 0
    consistencyScore: int = 0
    consistencyReason: str = ""
    status: str = ""  # pending | running | succeeded | failed | skipped
    statusDetail: str = ""
    detailStatus: str = "not_requested"
    detailError: str = ""
    detailSourceUsed: str = "base_listing_fallback"
    detailFieldsMerged: List[str] = Field(default_factory=list)
    baseFallbackUsed: bool = False
    httpStatus: int = 0
    pageType: str = "programme_detail"
    rawMarkdownChars: int = 0
    compactedMarkdownChars: int = 0
    compactionStrategy: str = ""
    chunkCount: int = 0
    candidatesBeforeCompaction: int = 0
    candidatesAfterFullPageDiscovery: int = 0
    candidatesLostToCompaction: int = 0
    renderTimeMs: int = 0
    markdownCharsBeforeCompaction: int = 0
    markdownCharsAfterCompaction: int = 0
    markdownChars: int = 0
    markdownPreview: str = ""
    descriptionSectionDetected: bool = False
    descriptionSectionHeading: str = ""
    descriptionSectionCharsBefore: int = 0
    descriptionSectionCharsAfter: int = 0
    descriptionPreserved: bool = False
    descriptionFallbackUsed: bool = False
    descriptionDroppedReason: str = ""
    descriptionCandidateBlocks: List[dict] = Field(default_factory=list)
    descriptionSelectedReason: str = ""
    descriptionDownrankedReasons: List[str] = Field(default_factory=list)
    modelUsed: str = ""
    extractedProgrammeCount: int = 0
    extractedProgrammeName: str = ""
    parsedResult: dict = Field(default_factory=dict)
    taskStartedAt: str = ""
    taskElapsedMs: int = 0
    pacingDelayAppliedMs: int = 0
    pacingRetryCount: int = 0
    renderElapsedMs: int = 0
    htmlCleanupElapsedMs: int = 0
    accordionExpansionElapsedMs: int = 0
    markdownConversionElapsedMs: int = 0
    markdownCompactionElapsedMs: int = 0
    fieldEnrichmentElapsedMs: int = 0
    fieldEnrichmentModelElapsedMs: int = 0
    modelCallElapsedMs: int = 0
    parseElapsedMs: int = 0
    mergeElapsedMs: int = 0
    accordionsFound: int = 0
    accordionsExpanded: int = 0
    tabsFound: int = 0
    tabsExpanded: int = 0
    modalsAttempted: int = 0
    modalsExpanded: int = 0
    expansionErrors: List[str] = Field(default_factory=list)
    fieldEnrichmentAttempted: bool = False
    fieldEnrichmentSkippedReason: str = ""
    fieldEnrichmentLinksFound: int = 0
    fieldEnrichmentLinksSelected: int = 0
    fieldEnrichmentPagesFetched: int = 0
    fieldEnrichmentPagesFailed: int = 0
    fieldEnrichmentPagesFromCache: int = 0
    fieldEnrichmentRulesExtracted: int = 0
    fieldEnrichmentRulesMatched: int = 0
    fieldEnrichmentRulesRejected: int = 0
    fieldEnrichmentFieldsFilled: int = 0
    fieldEnrichmentFieldsSkippedAmbiguous: int = 0
    fieldEnrichmentLinks: List[dict] = Field(default_factory=list)
    missingCriticalFields: List[str] = Field(default_factory=list)
    fieldEnrichmentTargetFields: List[str] = Field(default_factory=list)
    fieldEnrichmentPlanned: bool = False
    fieldEnrichmentLinksSkippedBecauseFieldsAlreadyStrong: int = 0
    fieldSources: dict = Field(default_factory=dict)
    essentialFieldsRequired: List[str] = Field(default_factory=list)
    essentialFieldsFound: List[str] = Field(default_factory=list)
    essentialFieldsMissing: List[str] = Field(default_factory=list)
    essentialFieldsAttemptedViaDetail: List[str] = Field(default_factory=list)
    essentialFieldsAttemptedViaEnrichment: List[str] = Field(default_factory=list)
    essentialFieldsUnresolvedReason: dict = Field(default_factory=dict)
    seedIntent: str = ""
    seedLevelPreference: str = ""
    candidateRankingReason: str = ""
    titleCleaned: bool = False
    originalTitle: str = ""
    cleanedTitle: str = ""
    titleCleanupReason: str = ""
    renderCrash: bool = False
    renderCrashReason: str = ""
    recoveredBrowserContext: bool = False
    taskFailedReason: str = ""
    warnings: List[str] = Field(default_factory=list)
    error: str = ""
    errorMessage: str = ""
class CrawlDetailExtractionSummary(BaseModel):
    enabled: bool = False
    depthOneEnabled: bool = False
    extractionMode: str = "audit"
    detailCandidatesFound: int = 0
    detailCandidatesSelected: int = 0
    detailPagesPlanned: int = 0
    detailPagesAttempted: int = 0
    detailPagesVisited: int = 0
    detailPagesSucceeded: int = 0
    detailPagesFailed: int = 0
    detailPagesSkipped: int = 0
    detailSkippedReasons: dict = Field(default_factory=dict)
    detailCompletionStatus: str = "not_requested"
    depthOneReady: bool = False
    detailRunMode: str = "uncapped"
    detailCapRequested: Optional[int] = None
    detailCapApplied: Optional[int] = None
    requestMaxRuntimeMs: Optional[int] = None
    requestMaxDetailRuntimeMs: Optional[int] = None
    modelCallCapRequested: Optional[int] = None
    modelCallCapApplied: Optional[int] = None
    detailStopReason: str = ""
    detailStopSource: str = ""
    eligibleDetailCandidateCount: int = 0
    baseRowsCreated: int = 0
    baseFallbackRowsUsed: int = 0
    finalRowsReturned: int = 0
    rowsDroppedAfterCandidateDiscovery: int = 0
    rowDropReasons: dict = Field(default_factory=dict)
    rowPreservationStatus: str = "not_requested"
    depthOneStatus: str = "not_requested"
    nonAwardShortCourseRejectedCount: int = 0
    attempted: int = 0
    extracted: int = 0
    skipped: int = 0
    failed: int = 0
    maxDetailPages: Optional[int] = None
    readyCandidatesAvailable: int = 0
    detailPagesSelected: int = 0
    totalDetailRenderTimeMs: int = 0
    totalMarkdownChars: int = 0
    stoppedByRuntimeBudget: bool = False
    stoppedReason: str = ""
    modelCallsAttempted: int = 0
    modelCallsSkippedBudget: int = 0
    detailTotalTaskElapsedMs: int = 0
    detailTotalRenderElapsedMs: int = 0
    detailTotalAccordionExpansionElapsedMs: int = 0
    detailTotalModelElapsedMs: int = 0
    detailTotalParseElapsedMs: int = 0
    detailTotalCompactionElapsedMs: int = 0
    detailTotalFieldEnrichmentElapsedMs: int = 0
    detailTotalFieldEnrichmentModelElapsedMs: int = 0
    requestPacing: dict = Field(default_factory=dict)
    enrichmentEnabled: bool = False
    enrichmentSkipped: bool = False
    enrichmentSkippedReason: str = ""
    uniqueEnrichmentPagesDiscovered: int = 0
    uniqueEnrichmentPagesSelected: int = 0
    uniqueEnrichmentPagesRendered: int = 0
    uniqueEnrichmentPagesFromCache: int = 0
    uniqueEnrichmentPagesFailed: int = 0
    uniqueEnrichmentPagesTimedOut: int = 0
    enrichmentPagesPlanned: int = 0
    enrichmentPagesRendered: int = 0
    enrichmentPagesParsed: int = 0
    enrichmentPagesSkipped: List[dict] = Field(default_factory=list)
    enrichmentCompletionStatus: str = "not_applicable"
    enrichmentCandidatesFound: int = 0
    enrichmentCandidatesAccepted: int = 0
    enrichmentCandidatesRejected: int = 0
    enrichmentCandidateTypes: dict = Field(default_factory=dict)
    enrichmentRejectReasons: dict = Field(default_factory=dict)
    enrichmentConfidence: List[dict] = Field(default_factory=list)
    enrichmentSelectionReasons: List[dict] = Field(default_factory=list)
    enrichmentRulesExtracted: int = 0
    enrichmentRulesMatched: int = 0
    enrichmentFieldsFilled: int = 0
    uniqueEnrichmentRulesExtracted: int = 0
    uniqueEnrichmentRulesMatched: int = 0
    uniqueEnrichmentFieldsFilled: int = 0
    enrichmentAvoidedDuplicateFetches: int = 0
    enrichmentTotalUniqueRenderElapsedMs: int = 0
    enrichmentTotalUniqueModelElapsedMs: int = 0
    enrichmentTotalRuleMatchElapsedMs: int = 0
    enrichmentTotalElapsedMs: int = 0
    uniqueEnrichmentPages: List[dict] = Field(default_factory=list)
    fatalErrors: List[dict] = Field(default_factory=list)
    recoverableErrors: List[dict] = Field(default_factory=list)
    detailPageCrashCount: int = 0
    detailRenderTimeoutCount: int = 0
    detailModelFailureCount: int = 0
    detailJsonParseFailureCount: int = 0
    browserRestartCount: int = 0
    detailRetriesAttempted: int = 0
    detailRetriesSucceeded: int = 0
    failedStage: str = ""
    failedTaskUrl: str = ""
class CrawlApiListingCandidateDiagnostic(BaseModel):
    sourceUrl: str = ""
    apiUrl: str = ""
    recordPath: str = ""
    recordTitle: str = ""
    recordUrl: str = ""
    recordContentType: str = ""
    status: str = ""
    reason: str = ""
    candidateKind: str = ""
    routeKind: str = ""
    confidence: int = 0
class CrawlSearchApiReplayDiagnostic(BaseModel):
    sourcePageUrl: str = ""
    discoveredFrom: str = ""
    templateUrl: str = ""
    replayUrl: str = ""
    status: str = ""
    httpStatus: int = 0
    candidateCount: int = 0
    recordsScanned: int = 0
    recordsRejected: int = 0
    reason: str = ""


class CrawlFrontendDiagnostics(BaseModel):
    jobId: str = ""
    sourceType: str = "generic"
    seedPageType: str = ""
    directDetailMode: bool = False
    listingRequired: bool = True
    queueCounts: dict = Field(default_factory=dict)
    completionStatus: str = "unknown"
    completionReasons: List[str] = Field(default_factory=list)
    universalComplete: bool = False
    requestPacing: dict = Field(default_factory=dict)
    sourceProvenanceSummary: dict = Field(default_factory=dict)
    extractDetailsRequested: bool = False
    normalExtractionAttempted: bool = False
    normalExtractionSucceeded: bool = False
    normalExtractionReturnedRows: int = 0
    candidateFallbackRowsCreated: int = 0
    candidateDiscoveryAttempted: bool = False
    candidateDiscoveryOnly: bool = False
    detailExtractionAttempted: bool = False
    finalOutputSource: str = ""
    candidateCount: int = 0
    finalCandidateCount: int = 0
    detailRunMode: str = "uncapped"
    detailCapRequested: Optional[int] = None
    detailCapApplied: Optional[int] = None
    requestMaxRuntimeMs: Optional[int] = None
    requestMaxDetailRuntimeMs: Optional[int] = None
    modelCallCapRequested: Optional[int] = None
    modelCallCapApplied: Optional[int] = None
    detailStopReason: str = ""
    detailStopSource: str = ""
    eligibleDetailCandidateCount: int = 0
    baseRowsCreated: int = 0
    baseFallbackRowsUsed: int = 0
    finalRowsReturned: int = 0
    rowsDroppedAfterCandidateDiscovery: int = 0
    rowDropReasons: dict = Field(default_factory=dict)
    rowPreservationStatus: str = "not_requested"
    detailsPlanned: int = 0
    detailsAttempted: int = 0
    detailsSucceeded: int = 0
    detailsFailed: int = 0
    detailsSkipped: int = 0
    shortCoursesRejected: int = 0
    nonProgrammeRejected: int = 0
    enrichmentEnabled: bool = False
    enrichmentSkipped: bool = False
    enrichmentSkippedReason: str = ""
    enrichmentPagesPlanned: int = 0
    enrichmentPagesRendered: int = 0
    enrichmentPagesParsed: int = 0
    enrichmentFieldsFilled: int = 0
    runtimeStoppedExecution: bool = False
    completionWasAffectedByRuntime: bool = False
    depthOneStatus: str = "not_requested"
    depthOneStatusReason: str = ""
    depthOneReady: bool = False
    partial: bool = False
    partialReason: str = ""
    warnings: List[str] = Field(default_factory=list)


class CrawlResponse(BaseModel):
    # Source connectors may attach isolated diagnostics without changing the
    # universal crawl response for normal university sites.
    model_config = ConfigDict(extra="allow")

    seedUrl: str = ""
    extractionMode: str = "audit"
    programmes: List[ExtractedProgram] = Field(default_factory=list)
    programmeCount: int = 0
    programs: List[ExtractedProgram] = Field(default_factory=list)
    programCount: int = 0
    catalogRows: List[CatalogCourseRow] = Field(default_factory=list)
    catalogRowCount: int = 0
    programmeCandidates: List[CrawlProgrammeCandidate] = Field(default_factory=list)
    discoveredProgrammeCount: int = 0
    debugProgrammeCandidateCount: int = 0
    phase1CandidateCount: int = 0
    diagnostics: Optional[CrawlDiagnostics] = None
    warnings: List[str] = Field(default_factory=list)
    modelUsed: str = ""
    source: str = "depth-1 crawl debug link analysis"
    debug: bool = True
    partial: bool = False
    partialReason: str = ""
    depthOneStatus: str = "not_requested"
    depthOneStatusReason: str = ""
    depthOneReady: bool = False
    frontendDiagnostics: CrawlFrontendDiagnostics = Field(
        default_factory=CrawlFrontendDiagnostics
    )
    responseMeta: Optional[ExtractionResponseMeta] = None
    responseAudit: Optional[ResponseContractAudit] = None
    debugRowContract: Optional[ResponseContractAudit] = None
    finalOutputSource: str = ""

    # Phase 1 debug outputs
    debugFilteredLinks: List[dict] = Field(default_factory=list)
    debugRejectedLinks: List[dict] = Field(default_factory=list)
    debugSearchForms: List[CrawlSearchFormDiagnostic] = Field(default_factory=list)
    debugInputs: List[CrawlInputDiagnostic] = Field(default_factory=list)
    debugButtons: List[CrawlButtonDiagnostic] = Field(default_factory=list)
    debugCapturedApis: List[CrawlApiDiagnostic] = Field(default_factory=list)
    debugEmbeddedJsonHints: List[CrawlEmbeddedJsonDiagnostic] = Field(default_factory=list)
    debugProgrammeTextBlocks: List[CrawlProgrammeTextBlockDiagnostic] = Field(default_factory=list)
    debugProgrammeCandidates: List[CrawlProgrammeCandidate] = Field(default_factory=list)
    debugProgrammeCandidateQuality: Optional[CrawlProgrammeCandidateQualitySummary] = None
    debugDetailExtraction: Optional[CrawlDetailExtractionSummary] = None
    debugDetailExtractions: List[CrawlDetailExtractionDiagnostic] = Field(default_factory=list)
    debugApiListingCandidates: List[CrawlApiListingCandidateDiagnostic] = Field(default_factory=list)
    debugSearchApiReplay: List[CrawlSearchApiReplayDiagnostic] = Field(default_factory=list)
    debugSourceDiscovery: Optional[CrawlSourceDiscoverySummary] = None
    debugSourcePageCandidates: List[CrawlSourcePageCandidate] = Field(default_factory=list)
    debugNextSourceCandidates: List[CrawlNextSourceCandidate] = Field(default_factory=list)
    debugSupportSourceCandidates: List[CrawlSupportSourceCandidate] = Field(default_factory=list)
