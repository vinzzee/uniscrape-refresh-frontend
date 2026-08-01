"""
UniScrape Backend - main.py v3.0
"""

import asyncio
import hashlib
import html
import json
import re
import time
import unicodedata

import httpx
import jwt as pyjwt
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from urllib.parse import parse_qsl, unquote, urlparse

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError
from config import (
    SHARED_PASSWORD,
    GOOGLE_CLIENT_ID,
    ADMIN_EMAILS,
    SESSION_SECRET,
    SESSION_DAYS,
    DISABLE_DOCS_IN_PRODUCTION,
    OPENROUTER_API_KEY,
    OPENROUTER_MODEL,
    OPENROUTER_URL,
    MAX_EXTRACTION_MARKDOWN_CHARS,
    NORMALIZE_PROGRAM_TITLE_AWARD_ORDER,
    ENABLE_DETAIL_ENRICHMENT,
    ALLOWED_ORIGINS,
    ALLOWED_ORIGIN_REGEX,
    USER_AGENT,
    NAVIGATION_TIMEOUT_MS,
    NETWORK_IDLE_TIMEOUT_MS,
    POST_LOAD_WAIT_MS,
    POST_SCROLL_WAIT_MS,
    POST_CLICK_WAIT_MS,
    MAX_LINKS,
    MAX_PROGRAM_LINKS,
    MAX_PROGRAM_CARDS,
    MAX_CAPTURED_RESPONSES,
    MAX_RESPONSE_BODY_CHARS,
    MAX_PAGINATION_PAGES,
    CRAWL_HARD_MAX_PAGES,
    CRAWL_LINK_SCORE_THRESHOLD,
    PROGRAMME_CANDIDATE_MIN_CONFIDENCE,
    PROGRAMME_CANDIDATE_MAX_DEBUG,
    SOURCE_PAGE_MIN_SCORE,
    SOURCE_PAGE_ANALYSE_MIN_SCORE,
    HEALTHY_SEED_PROGRAMME_CANDIDATE_THRESHOLD,
    DETAIL_SNAPSHOT_INITIAL_STRONG_SCORE,
    DETAIL_SNAPSHOT_SWITCH_MARGIN,
)
from parsers.json_recovery import (
    extract_json_payload_from_model_text,
    extract_balanced_json_objects_from_text,
    safe_parse_json_text,
)
from processing.normalization import (
    TRAILING_PROGRAM_AWARD_RE,
    LEADING_PROGRAM_AWARD_RE,
    AWARD_CANONICAL_CASE,
    canonicalise_program_award,
    clean_catalog_fee_values,
    clean_programme_title,
    normalize_program_title_award_order,
)
from processing.markdown import (
    text_from_html,
    detail_text_from_html,
    build_extraction_markdown,
    strip_detail_page_listing_context,
    detect_page_type,
    build_detail_markdown_from_html,
    build_detail_markdown_with_diagnostics,
)
from processing.preparsers import preparse_program_blocks
from processing.enrichment import (
    build_cross_programme_enrichment_plan,
    build_programme_scope_context,
    canonicalize_enrichment_url,
    classify_enrichment_candidate,
    classify_field_enrichment_page_type,
    extract_scoped_rules_from_snippets,
    match_scoped_enrichment_rule,
    select_field_enrichment_links,
    select_relevant_enrichment_snippets,
    split_enrichment_snippets,
)
from processing.compaction import (
    MARKDOWN_COMPACTION_POSITIVE_SIGNALS,
    MARKDOWN_COMPACTION_NOISE_SIGNALS,
    MARKDOWN_COMPACTION_DEGREE_RE,
    normalize_markdown_section_for_dedupe,
    extract_markdown_section_title,
    markdown_blocks_for_compaction,
    split_oversized_markdown_section,
    split_markdown_into_compaction_sections,
    score_markdown_compaction_section,
    trim_markdown_section_for_budget,
    compact_markdown_for_extraction,
    compact_detail_markdown_for_extraction,
    detect_programme_description_section,
    build_preserved_description_markdown,
)
from processing.page_type import (
    _normalise_url_path,
    _last_url_slug,
    _slug_to_words,
    _looks_like_listing_url,
    _looks_like_specific_program_slug,
    classify_universal_page_type,
    infer_url_page_kind,
)
from processing.universal_jobs import (
    UniversalCrawlJob,
    UniversalRequestPacer,
    create_universal_job,
)
from processing.depth1_diagnostics import (
    classify_failure_reason,
    summarize_pagination_states,
)
from processing.ucas import (
    build_ucas_crawl_response,
    build_ucas_extract_response,
    extract_ucas,
    is_ucas_url,
)
from processing.ucas_jobs import (
    cancel_ucas_job,
    create_ucas_job,
    get_ucas_job,
    schedule_ucas_job,
)
from parsers.catalog_parser import (
    normalize_catalog_level_of_study,
    catalog_row_field_value,
    coerce_catalog_rows_from_payload,
    coerce_catalog_rows_from_jsonish_text,
    parse_catalog_model_response,
)
from parsers.audit_parser import (
    recover_programme_objects_from_jsonish_text,
    extracted_program_field_names,
    validate_extracted_programs,
    enforce_verbatim_programme_descriptions,
)
from schemas import (
    RenderRequest,
    RenderLink,
    ProgramCard,
    CapturedProgram,
    CapturedApiResponse,
    RenderStats,
    RenderResponse,
    ExtractRequest,
    VerifyAccessRequest,
    VerifyAccessResponse,
    GoogleSignInRequest,
    SetNameRequest,
    AuthStatusResponse,
    PendingUserOut,
    ApprovedUserOut,
    ApprovalActionRequest,
    ExtractedProgram,
    CatalogCourseRow,
    ExtractionResponseMeta,
    ResponseContractAudit,
    ExtractResponse,
    CrawlRequest,
    UcasJobCreateRequest,
    UcasJobStatusResponse,
    UcasJobResultsResponse,
    CrawlSearchFormDiagnostic,
    CrawlInputDiagnostic,
    CrawlButtonDiagnostic,
    CrawlApiDiagnostic,
    CrawlEmbeddedJsonDiagnostic,
    CrawlProgrammeTextBlockDiagnostic,
    CrawlProgrammeCandidate,
    CrawlNextSourceCandidate,
    CrawlSupportSourceCandidate,
    CrawlSourcePageCandidate,
    CrawlSourceDiscoverySummary,
    CrawlDiagnostics,
    CrawlProgrammeCandidateQualitySummary,
    DepthOneEligibilityResult,
    ScopedEnrichmentRule,
    CrawlDetailExtractionDiagnostic,
    CrawlDetailExtractionSummary,
    CrawlApiListingCandidateDiagnostic,
    CrawlSearchApiReplayDiagnostic,
    CrawlFrontendDiagnostics,
    CrawlResponse,
)


TERMINAL_CANDIDATE_FALLBACK_PATCH = "backend_live_response_trace_v1"


# URL patterns that suggest a network response may contain course/programme data
CAPTURE_URL_PATTERNS = re.compile(
    r"(search|course|courses|programme|programmes|program|programs|"
    r"study|api|json|catalogue|catalog|results|listing|fetch|query|"
    r"undergraduate|postgraduate|degree|find|browse)",
    re.IGNORECASE,
)

# URL patterns to always skip when capturing (analytics, tracking, assets, vendor JS)
CAPTURE_SKIP_PATTERNS = re.compile(
    r"(google-analytics|googletagmanager|facebook\.com|twitter\.com|"
    r"linkedin\.com|doubleclick|hotjar|segment\.io|cloudflareinsights|"
    r"\.css(\?|$)|\.woff2?(\?|$)|\.png(\?|$)|\.jpg(\?|$)|\.gif(\?|$)|"
    r"\.svg(\?|$)|cookie|privacy|gdpr|login|logout|signin|signup|"
    r"analytics|tracking|beacon|pixel|impression|"
    r"bootstrap|jquery|popper|swiper|slick|vendor|vendors|runtime|webpack|"
    r"edology|sdk\.js|bundle\.min\.js|theme(s)?/.*/assets|wp-content/.*/assets)",
    re.IGNORECASE,
)

CAPTURE_VENDOR_JS_PATTERNS = re.compile(
    r"(\.min\.js(\?|$)|/assets/|/vendor/|/vendors/|bootstrap|jquery|popper|swiper|slick|"
    r"runtime|webpack|sdk\.js|edology|googletagmanager|analytics|tracking|pixel)",
    re.IGNORECASE,
)

# JSON keys that suggest a record contains a program name
JSON_PROGRAM_NAME_KEYS = {
    "name", "title", "coursetitle", "programmetitle", "programname",
    "coursename", "label", "awardtitle", "displayname", "course",
    "programme", "program", "coursetitle", "moduletitle",
}

# JSON keys that suggest a record contains a program URL
JSON_PROGRAM_URL_KEYS = {
    "url", "link", "path", "slug", "href", "courseurl", "programmeurl",
    "programurl", "uri", "permalink",
}

API_PROGRAMME_CONTENT_TYPE_HINTS = {
    "programme",
    "program",
    "course",
    "coursepage",
    "programmePage",
    "programPage",
    "undergraduateProgramme",
    "postgraduateProgramme",
    "researchProgramme",
    "degree",
    "qualification",
}

API_PROGRAMME_CONTENT_TYPE_HINTS_LOWER = {
    x.lower() for x in API_PROGRAMME_CONTENT_TYPE_HINTS
}

API_NON_PROGRAMME_CONTENT_TYPE_HINTS_LOWER = {
    "article",
    "news",
    "listingnews",
    "event",
    "blog",
    "contentpage",
    "homepage",
    "image",
    "asset",
    "file",
    "document",
    "person",
    "staffprofile",
    "siteconfig",
    "navigation",
    "menu",
    "banner",
    "carousel",
    "testimonial",
    "location",
    "campus",
}

API_TITLE_KEYS = [
    "title",
    "titleHtml",
    "htmlTitle",
    "resultTitle",
    "entryTitle",
    "name",
    "displayName",
    "courseTitle",
    "programmeTitle",
    "programTitle",
    "qualificationTitle",
    "heading",
    "label",
]

API_URL_KEYS = [
    "url",
    "href",
    "uri",
    "path",
    "slug",
    "link",
    "liveUrl",
    "displayUrl",
    "clickTrackingUrl",
    "indexUrl",
    "resultUrl",
    "documentUrl",
    "canonicalUrl",
    "publicUrl",
    "courseUrl",
    "programmeUrl",
    "programUrl",
    "entryUrl",
]

GENERIC_FACET_VALUE_TITLES = {
    "foundation",
    "undergraduate",
    "postgraduate",
    "research",
    "online",
    "campus",
    "uk",
    "dubai",
    "malaysia",
    "edinburgh",
    "scottish borders",
    "orkney",
}

API_LEVEL_KEYS = [
    "level",
    "Level",
    "studyLevel",
    "courseLevel",
    "programme_level",
    "study_level",
    "programmeLevel",
    "programLevel",
    "qualificationLevel",
    "awardLevel",
]

API_RESULT_ARRAY_KEYS = [
    "items",
    "results",
    "resultPacket",
    "response",
    "result",
    "entries",
    "programmes",
    "programs",
    "courses",
    "records",
    "hits",
    "data",
    "children",
    "featuredResults",
    "featuredEntries",
]

# Keywords that suggest a link leads to a program or course page
PROGRAM_KEYWORDS = {
    "course", "courses", "programme", "programmes", "program", "programs",
    "undergraduate", "postgraduate", "bachelor", "bachelors", "masters",
    "master", "msc", "ma ", " ma-", "/ma-", "mba", "bsc", "ba ", " ba-",
    "/ba-", "beng", "phd", "doctorate", "doctoral", "diploma", "certificate",
    "degree", "degrees", "study", "faculty", "school-of", "department",
    "postgrad", "undergrad",
}

PROGRAM_CARD_KEYWORDS = {
    "duration", "intake", "start date", "start dates", "study mode", "mode",
    "delivery", "delivered", "campus", "location", "fees", "fee", "tuition",
    "entry", "requirements", "qualification", "award", "level", "ucas",
    "full-time", "part-time", "online", "blended", "on campus", "on-campus",
}

STRONG_PROGRAM_TITLE_KEYWORDS = {
    "ba ", "bsc", "ma ", "msc", "mba", "phd", "beng", "llb", "hnd", "hnc",
    "bachelor", "master", "diploma", "certificate", "foundation", "degree",
}

GENERIC_REJECT_KEYWORDS = {
    "portfolio", "what is a portfolio", "why is a portfolio important",
    "interview process", "cookie", "privacy", "newsletter", "follow us",
    "social media", "login", "sign in", "menu", "navigation",
}

JUNK_LINK_PATTERNS = re.compile(
    r"(facebook\.com|instagram\.com|linkedin\.com|twitter\.com|x\.com|"
    r"youtube\.com|youtu\.be|tiktok\.com|snapchat\.com|threads\.net|"
    r"wa\.me|whatsapp\.com|mailto:|tel:|cookie|privacy|terms|gdpr|"
    r"login|logout|signin|signup|share=|/share/|/social/)",
    re.IGNORECASE,
)

COOKIE_BUTTON_TEXTS = [
    "accept all", "accept cookies", "accept", "agree", "i agree",
    "allow all", "allow cookies", "ok", "okay", "got it",
    "continue", "close", "dismiss", "i understand",
]

LOAD_MORE_TEXTS = [
    "load more", "show more", "view more", "more results", "see more",
    "load courses", "show courses", "view all", "load all", "show all results",
    "more programmes", "more programs",
]

DETAIL_REVEAL_TEXTS = [
    "details", "course details", "programme details", "program details",
    "overview", "course overview", "key information", "key info",
    "entry requirements", "fees", "tuition", "intakes", "dates",
    "duration", "study mode", "delivery", "show details", "more details",
    "read more", "learn more",
]

# ---- Depth-1 crawl config: Phase 1 link analysis only ----

# URL path segments that are strong positive signals for programme detail pages.
CRAWL_POSITIVE_PATH_SEGMENTS = re.compile(
    r"/(course|courses|programme|programmes|program|programs|"
    r"undergraduate|postgraduate|degrees|degree|modules|"
    r"ba-|bsc-|beng-|bba-|llb-|ma-|msc-|mba-|meng-|mres-|mphil-|llm-|"
    r"pgdip-|pgcert-|phd-|dphil-|dba-|foundation-)",
    re.IGNORECASE,
)

# URL/path/link targets that are almost never programme detail pages.
CRAWL_REJECT_PATTERNS = re.compile(
    r"(\/apply|\/application|apply-now|\/admissions\/apply|"
    r"\/contact|\/enquire|\/enquiry|\/enquiry-form|"
    r"\/portfolio|\/events|\/news|\/blog|\/staff|\/about|"
    r"\/login|\/register|\/sign-in|\/sign-up|\/account|"
    r"\/search\?|\/find\?|\/privacy|\/cookie|\/terms|\/sitemap|"
    r"\/accessibility|\/faqs|\/faq|\/help|\/support|"
    r"\/study\/why-study|"
    r"\/study\/international-students|"
    r"\/study\/widening-access|"
    r"\/study\/fees-and-funding|"
    r"\/study\/how-to-apply|"
    r"\/study\/subjects\/?$|"
    r"\/visit-us|"
    r"\/campuses|"
    r"\/student-support|"
    r"\/campus-life|"
    r"\/student-life|"
    r"\/life-at|"
    r"\/accommodation|"
    r"\/offer-holders|"
    r"\/open-days|"
    r"\/clearing|"
    r"\/alumni|\/research|\/library|\/careers|\/jobs|"
    r"\/social|\/facebook|\/twitter|\/instagram|\/linkedin|\/youtube|"
    r"\/press|\/media|\/news-and-events|"
    r"javascript:|mailto:|tel:|"
    r"\.pdf($|\?)|\.docx?($|\?)|\.xlsx?($|\?)|\.pptx?($|\?)|\.zip($|\?))",
    re.IGNORECASE,
)

# Link text that usually indicates navigation/utility rather than a programme.
CRAWL_REJECT_LINK_TEXT = re.compile(
    r"^(apply|apply now|enquire|enquire now|contact us|find out more|"
    r"read more|learn more|view more|more info|"
    r"back to top|skip to|cookie|privacy|terms|login|sign in|"
    r"home|search|menu|close|open|toggle|expand|collapse|"
    r"facebook|twitter|x|instagram|linkedin|youtube|"
    r"next|previous|back|forward|\d+)$",
    re.IGNORECASE,
)

# Degree abbreviations in link text are strong programme signals.
CRAWL_DEGREE_IN_TEXT = re.compile(
    r"\b(BSc|BA|BEng|BBA|BComm|LLB|BEd|BArch|"
    r"MSc|MA|MBA|MEng|MRes|MPhil|LLM|PgDip|PgCert|"
    r"PhD|DPhil|DBA|EdD|"
    r"HND|HNC|Foundation|Diploma|Certificate)\b",
    re.IGNORECASE,
)


# ---- Phase 1.2 programme candidate config ----

# Candidate URLs with these patterns are usually support/admissions/marketing pages,
# not actual programme detail pages. These should not become programme candidates
# unless an API explicitly marks them as programme records.
PROGRAMME_CANDIDATE_REJECT_PATTERNS = re.compile(
    r"("
    r"offer-holder|offer-holders|"
    r"/fees-and-funding|/funding|/financing-your-studies|/finance|"
    r"/course-fees|/tuition-fees|/living-costs|"
    r"/how-to-apply|/apply|/application|/admissions|"
    r"/mature-students|/international-students|"
    r"/student-support|/support|/student-life|/campus-life|"
    r"/open-days|/events|/visit-us|/campus-tours|"
    r"/clearing|"
    r"/why-study|"
    r"/contact|/enquire|/about|/news|/blog|/research|"
    r"/privacy|/terms|/cookies|/accessibility"
    r")",
    re.IGNORECASE,
)

PROGRAMME_CANDIDATE_MEDIA_REJECT_PATTERNS = re.compile(
    r"("
    r"/image-library/|"
    r"/programmebanners?/|"
    r"/programbanners?/|"
    r"/assets?/|"
    r"/media/|"
    r"/images?/|"
    r"\.jpg($|\?)|"
    r"\.jpeg($|\?)|"
    r"\.png($|\?)|"
    r"\.webp($|\?)|"
    r"\.gif($|\?)|"
    r"\.svg($|\?)|"
    r"\.avif($|\?)"
    r")",
    re.IGNORECASE,
)

PROGRAMME_CANDIDATE_ASSET_CONTENT_TYPES = {
    "image",
    "asset",
    "media",
    "video",
    "document",
    "file",
}

# Positive URL patterns for likely programme detail records.
PROGRAMME_CANDIDATE_POSITIVE_URL_PATTERNS = re.compile(
    r"("
    r"/courses?/[^/?#]+|"
    r"/programmes?/[^/?#]+|"
    r"/programs?/[^/?#]+|"
    r"/offre-de-formation/[^?#]+|"
    r"/study/[^?#]*/(undergraduate|postgraduate)/[^?#]+|"
    r"/undergraduate/[^?#]+|"
    r"/postgraduate/[^?#]+|"
    r"/degree/[^?#]+|"
    r"/degrees/[^?#]+"
    r")",
    re.IGNORECASE,
)

# Strong title/name signals.
PROGRAMME_CANDIDATE_TITLE_DEGREE_RE = re.compile(
    r"\b("
    r"BA|BSc|BEng|BBA|BComm|LLB|BEd|BArch|"
    r"MA|MSc|MBA|MEng|MRes|MPhil|LLM|"
    r"PhD|DPhil|DBA|EdD|"
    r"PgDip|PgCert|HND|HNC|"
    r"Foundation Degree|Foundation|Diploma|Certificate|"
    r"DU|DIU|FQ"
    r")\b",
    re.IGNORECASE,
)

# ---- Phase 1.3 source page discovery config ----

SOURCE_PAGE_POSITIVE_URL_RE = re.compile(
    r"("
    r"/courses?/?$|"
    r"/courses?/[^?#]*$|"
    r"/programmes?/?$|"
    r"/programs?/?$|"
    r"/search/programmes?|"
    r"/search/programs?|"
    r"/course-search|"
    r"/course-finder|"
    r"/find-a-course|"
    r"/study/[^?#]*$|"
    r"/study/subjects?|"
    r"/subjects?/?$|"
    r"/undergraduate/?$|"
    r"/undergraduate/courses?|"
    r"/postgraduate/?$|"
    r"/postgraduate/courses?|"
    r"/schools?/[^?#]*|"
    r"/facult(y|ies)/[^?#]*|"
    r"/departments?/[^?#]*|"
    r"/catalogue|"
    r"/catalog|"
    r"/offre-de-formation|"
    r"/formations?|"
    r"/diplomes?|"
    r"/degrees?|"
    r"/academics?|"
    r")",
    re.IGNORECASE,
)

SOURCE_PAGE_POSITIVE_TEXT_RE = re.compile(
    r"("
    r"courses?|"
    r"programmes?|"
    r"programs?|"
    r"degrees?|"
    r"undergraduate|"
    r"postgraduate|"
    r"subjects?|"
    r"areas of study|"
    r"study areas|"
    r"find a course|"
    r"course search|"
    r"programme search|"
    r"program search|"
    r"course finder|"
    r"catalogue|"
    r"catalog|"
    r"facult(y|ies)|"
    r"schools?|"
    r"departments?|"
    r"formations?|"
    r"diplomes?|"
    r"offre de formation"
    r")",
    re.IGNORECASE,
)

SOURCE_PAGE_REJECT_URL_RE = re.compile(
    r"("
    r"/apply|/application|/admissions/apply|"
    r"/contact|/enquire|/enquiry|"
    r"/about|/news|/blog|/events|"
    r"/privacy|/terms|/cookies|/accessibility|"
    r"/login|/account|/portal|"
    r"/staff|/alumni|/careers|/jobs|"
    r"/research(?!/degrees)|"
    r"/library|"
    r"/accommodation|"
    r"/visit-us|/open-days|/campus-tours|"
    r"/student-support|/student-life|/campus-life|"
    r"/fees-and-funding|/funding|/tuition|/scholarships?|"
    r"\.pdf($|\?)|\.docx?($|\?)|\.xlsx?($|\?)|\.pptx?($|\?)|"
    r"\.jpg($|\?)|\.jpeg($|\?)|\.png($|\?)|\.webp($|\?)|\.gif($|\?)|\.svg($|\?)"
    r")",
    re.IGNORECASE,
)

SOURCE_PAGE_WEAK_SUPPORT_RE = re.compile(
    r"("
    r"fees?|funding|scholarships?|"
    r"entry requirements?|"
    r"english language|"
    r"how to apply|"
    r"international students?|"
    r"student support|"
    r"accommodation|"
    r"open days?"
    r")",
    re.IGNORECASE,
)

PROGRAMME_DETAIL_ROUTE_RE = re.compile(
    r"("
    r"/courses?/[^/?#]+/?$|"
    r"/programmes?/[^/?#]+/?$|"
    r"/programs?/[^/?#]+/?$|"
    r"/offre-de-formation/[^?#]+\.html$|"
    r"/formations?/[^?#]+|"
    r"/degree(s)?/[^?#]+"
    r")",
    re.IGNORECASE,
)

ACADEMIC_YEAR_SEGMENT_RE = re.compile(r"^20\d{2}-\d{2}$", re.IGNORECASE)

COURSE_START_PERIOD_SEGMENT_RE = re.compile(
    r"^(january|february|march|april|may|june|july|august|september|october|november|december)$",
    re.IGNORECASE,
)

COURSE_STUDY_MODE_SEGMENT_RE = re.compile(
    r"(full-time|part-time|part-time-day-release|online|distance-learning|sandwich|placement|blended)",
    re.IGNORECASE,
)

COURSE_AWARD_OR_PROGRAMME_SIGNAL_RE = re.compile(
    r"("
    r"ba-honours|bsc-honours|llb-honours|beng-honours|ma-honours|"
    r"meng|msc|mba|foundation|degree|honours|undergraduate|postgraduate"
    r")",
    re.IGNORECASE,
)

COURSE_CARD_LEVEL_LABEL_RE = re.compile(
    r"^(undergraduate|postgraduate|foundation|short course|research)$",
    re.IGNORECASE,
)

COURSE_CARD_METADATA_LABEL_RE = re.compile(
    r"\b("
    r"start date|duration|study mode|location|attendance|delivery|campus|"
    r"apply|find out more|intakes?|delivered on|learn more|apply now"
    r")\b",
    re.IGNORECASE,
)

COURSE_CARD_AWARD_LINE_RE = re.compile(
    r"^(BA|BSc|LLB|BEng|MEng|MA|MSc|MBA|Foundation|FdA|FdSc)(\s+(Honours|\(Hons\)|Hons))?$",
    re.IGNORECASE,
)

COURSE_TITLE_POLLUTION_RE = re.compile(
    r"\b("
    r"start date|duration|study mode|location|delivered on|intakes?|"
    r"learn more|apply now|find out more|attendance|delivery|campus"
    r")\b",
    re.IGNORECASE,
)

PROGRAMME_SLUG_PREFIX_RE = re.compile(
    r"^(degree|bachelor|bachelors|master|masters|mba|doctorate|phd|"
    r"diploma|certificate|foundation|course|programme|program|grado|curso|doctorado)-|"
    r"-(degree|bachelor|bachelors|master|masters|mba|doctorate|phd|"
    r"diploma|certificate|foundation|course|programme|program|grado|curso|doctorado)(-|$)",
    re.IGNORECASE,
)

PROGRAMME_BROAD_LISTING_SLUG_RE = re.compile(
    r"^("
    r"degree-programmes?|postgraduate-programmes?|doctorate-programmes?|"
    r"undergraduate-programmes?|academic-programs?|academic-programmes?|"
    r"courses?|programmes?|programs?|mba|masters?|bachelors?|doctorates?|"
    r"grado|grados|curso|cursos|master|doctorado"
    r")$",
    re.IGNORECASE,
)

PROGRAMME_BROAD_LISTING_PATH_RE = re.compile(
    r"/("
    r"degree-programmes?|postgraduate-programmes?|doctorate-programmes?|"
    r"undergraduate-programmes?|academic-programs?|academic-programmes?|"
    r"courses?|programmes?|programs?"
    r")/",
    re.IGNORECASE,
)

PROGRAMME_CATEGORY_SLUG_RE = re.compile(
    r"^("
    r"(qualifying|official|private|all|online|part-time|full-time|international|"
    r"undergraduate|postgraduate|doctorate|phd|mba|masters?|bachelors?)"
    r"-(masters?|bachelors?|degree|degrees|programmes?|programs?|courses?)"
    r"(-(degrees?|programmes?|programs?|courses?))?|"
    r"(masters?|bachelors?|doctorate|phd|mba|degree|degrees|programmes?|programs?|courses?)"
    r"-(qualifying|official|private|all|online|part-time|full-time|international)|"
    r"all-(degree|postgraduate|undergraduate|doctorate|phd|masters?|bachelors?)-"
    r"(programmes?|programs?|courses?)|"
    r"(doctorate|phd|postgraduate|undergraduate|degree|academic)-"
    r"(programmes?|programs?|courses?)"
    r")$",
    re.IGNORECASE,
)

PROGRAMME_SPECIFIC_SLUG_SIGNAL_RE = re.compile(
    r"\b("
    r"engineering|science|technology|management|business|economics|finance|"
    r"accounting|law|medicine|nursing|education|psychology|design|art|"
    r"marketing|trade|automation|energy|petroleum|chemical|mechanical|"
    r"computer|biomedicine|biomedical|relations|coaching|data|derecho|"
    r"ciencias|datos"
    r")\b",
    re.IGNORECASE,
)

PROGRAMME_SLUG_SUPPORT_TOKEN_RE = re.compile(
    r"(^|-)"
    r"(fees?|funding|tuition|apply|application|admission|admissions|"
    r"scholarships?|faq|download|about|news|contact|accommodation|"
    r"insurance|registration|alumni|student|affairs)"
    r"(-|$)",
    re.IGNORECASE,
)

PROGRAMME_LISTING_CONTEXT_RE = re.compile(
    r"\b("
    r"undergraduate programs?|undergraduate programmes?|master programs?|master programmes?|"
    r"ph\.?\s*d\.?\s*programs?|ph\.?\s*d\.?\s*programmes?|degree programs?|degree programmes?|"
    r"bachelor programs?|bachelor programmes?|postgraduate programs?|postgraduate programmes?|"
    r"programmes?|programs?|courses?|admission|admissions"
    r")\b",
    re.IGNORECASE,
)

PROGRAMME_CONTEXT_PATH_RE = re.compile(
    r"/("
    r"admission|admissions|undergraduate|postgraduate|master|masters|phd|doctorate|"
    r"program|programme|programs|programmes|courses"
    r")(/|$)",
    re.IGNORECASE,
)

OPAQUE_DETAIL_PATH_RE = re.compile(
    r"("
    r"\.(html?|shtml)$|"
    r"/[a-f0-9]{12,}\.(html?|shtml)$|"
    r"/\d{4,}\.(html?|shtml)$|"
    r"/[a-z0-9]{12,}$"
    r")",
    re.IGNORECASE,
)

OPAQUE_REJECT_ROUTE_RE = re.compile(
    r"("
    r"/index\.(html?|shtml)$|"
    r"/faq(/|$)|/scholarships?(/|$)|/download(/|$)|"
    r"/about(/|$)|/news(/|$)|/contact(/|$)|"
    r"/student-affairs(/|$)|/academic-affairs(/|$)|"
    r"/registration(/|$)|/accommodation(/|$)|/insurance(/|$)|/alumni(/|$)"
    r")",
    re.IGNORECASE,
)

SUPPORT_OR_NAVIGATION_TEXT_RE = re.compile(
    r"^("
    r"admissions?|scholarships?|faq|download center|downloads?|about us|about|news|contact|"
    r"student affairs|academic affairs|registration|accommodation|insurance|alumni|"
    r"apply|apply now|learn more|read more|find out more|home|more|details?|overview|"
    r"fees?|funding|tuition|privacy|terms|cookies?"
    r")$",
    re.IGNORECASE,
)

SEARCH_OR_LISTING_PATH_RE = re.compile(
    r"("
    r"/course-search(?:/|$)|"
    r"/find-a-course(?:/|$)|"
    r"/search(?:/|$)|"
    r"/courses?/search(?:/|$)|"
    r"/programmes?/search(?:/|$)|"
    r"/programs?/search(?:/|$)"
    r")",
    re.IGNORECASE,
)

LISTING_QUERY_PARAM_RE = re.compile(
    r"^(page|p|start|offset|limit|sort|order|filter|filters?|q|query|search|keyword|keywords?|"
    r"course_type|type|level|subject|location|mode|attendance|study_mode|f(\[.*\])?)$",
    re.IGNORECASE,
)

PAGINATION_LINK_TEXT_RE = re.compile(
    r"^("
    r"current\s+page(\s+\d+)?|last\s+page.*|first\s+page.*|next|previous|prev|"
    r"start|end|\d+|page\s+\d+"
    r")$",
    re.IGNORECASE,
)

GENERIC_BROWSE_OR_CATEGORY_LABEL_RE = re.compile(
    r"^("
    r"find\s+a\s+course|browse\s+all.*|undergraduate\s+courses?|postgraduate\s+courses?|"
    r"short\s+courses?|research\s+degrees?|degree\s+apprenticeships?|courses?|"
    r"programmes?|programs?|all\s+courses?|all\s+programmes?|all\s+programs?|"
    r"degree\s+programmes?|degree\s+programs?|postgraduate\s+programmes?|"
    r"postgraduate\s+programs?|undergraduate\s+programmes?|undergraduate\s+programs?"
    r")$",
    re.IGNORECASE,
)

SOURCE_ROUTE_RE = re.compile(
    r"("
    r"/courses?/?$|"
    r"/programmes?/?$|"
    r"/programs?/?$|"
    r"/search/programmes?|"
    r"/search/programs?|"
    r"/course-search|"
    r"/course-finder|"
    r"/find-a-course|"
    r"/subjects?/?$|"
    r"/subjects?/[^?#]+/?$|"
    r"/study/subjects?/?$|"
    r"/study/subjects?/[^?#]+/?$|"
    r"/undergraduate/?$|"
    r"/postgraduate/?$|"
    r"/schools?/[^?#]+/?$|"
    r"/facult(y|ies)/[^?#]+/?$|"
    r"/departments?/[^?#]+/?$|"
    r"/catalogue|"
    r"/catalog|"
    r"/offre-de-formation/?$"
    r")",
    re.IGNORECASE,
)

SUPPORT_ENRICHMENT_ROUTE_RE = re.compile(
    r"("
    r"/fees?|/funding|/tuition|/scholarships?|"
    r"/entry-requirements?|"
    r"/english-language|/language-requirements?|"
    r"/how-to-apply|/apply|/admissions?|"
    r"/international-students?|"
    r"/visa|"
    r"/living-costs?|"
    r"/accommodation"
    r")",
    re.IGNORECASE,
)

IRRELEVANT_ROUTE_RE = re.compile(
    r"("
    r"/news|/blog|/events|"
    r"/about|/contact|"
    r"/privacy|/terms|/cookies|/accessibility|"
    r"/staff|/alumni|/careers|/jobs|"
    r"/research(?!/degrees)|"
    r"/library|"
    r"/visit-us|/open-days|/campus-tours|"
    r"\.pdf($|\?)|\.docx?($|\?)|\.xlsx?($|\?)|\.pptx?($|\?)|"
    r"\.jpg($|\?)|\.jpeg($|\?)|\.png($|\?)|\.webp($|\?)|\.gif($|\?)|\.svg($|\?)"
    r")",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Playwright browser lifecycle
# ---------------------------------------------------------------------------

_playwright = None
_browser    = None
_browser_restart_lock = asyncio.Lock()


async def recover_detail_browser_context(fallback_context):
    """
    Return a fresh browser context after a crash/closed-context failure.

    The browser process is restarted at most when it is actually disconnected.
    """
    global _browser

    browser_restarted = False
    async with _browser_restart_lock:
        browser = _browser
        connected = False
        if browser is not None:
            try:
                connected = bool(browser.is_connected())
            except Exception:
                connected = True

        if not connected and _playwright is not None:
            try:
                _browser = await _playwright.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                    ],
                )
                browser = _browser
                browser_restarted = True
            except Exception:
                browser = None

        if browser is not None:
            try:
                fresh_context = await browser.new_context(
                    user_agent=USER_AGENT,
                    viewport={"width": 1280, "height": 900},
                    java_script_enabled=True,
                )
                return fresh_context, browser_restarted
            except Exception:
                pass

    return fallback_context, browser_restarted

# ---------------------------------------------------------------------------
# User store - IN MEMORY ONLY. Resets on every Railway redeploy/restart.
# Admin emails always work regardless of restarts (checked directly against
# ADMIN_EMAILS, never stored). Non-admin approvals are lost on redeploy and
# must be re-approved. This is a deliberate short-term tradeoff - upgrade to
# a persistent store (SQLite/Postgres) once the broader database work begins.
# ---------------------------------------------------------------------------
_approved_users: dict[str, dict] = {}
_pending_users: dict[str, dict] = {}

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _playwright, _browser
    _playwright = await async_playwright().start()
    _browser = await _playwright.chromium.launch(
        headless=True,
        args=[
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
        ],
    )
    print("Playwright browser started.")
    yield
    await _browser.close()
    await _playwright.stop()
    print("Playwright browser stopped.")

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = FastAPI(
    title="UniScrape API",
    description="Renders university pages with Playwright and extracts structured program data via OpenRouter.",
    version="4.2.4",
    lifespan=lifespan,
    docs_url=None if DISABLE_DOCS_IN_PRODUCTION else "/docs",
    redoc_url=None if DISABLE_DOCS_IN_PRODUCTION else "/redoc",
    openapi_url=None if DISABLE_DOCS_IN_PRODUCTION else "/openapi.json",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    allow_methods=["POST", "GET", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)

bearer_scheme = HTTPBearer(
    auto_error=False,
    description="UniScrape session token returned after approved Google sign-in.",
)

def stable_text_hash(value: str | None) -> str:
    if not value:
        return ""
    return hashlib.sha256(value.encode("utf-8", errors="ignore")).hexdigest()[:16]

def is_valid_access_code(value: Optional[str]) -> bool:
    return bool(SHARED_PASSWORD) and bool(value) and value == SHARED_PASSWORD

def require_valid_access_code(
    value: Optional[str],
    *,
    not_configured_detail: str,
    invalid_detail: str,
) -> None:
    if not SHARED_PASSWORD:
        raise HTTPException(status_code=503, detail=not_configured_detail)

    if not is_valid_access_code(value):
        raise HTTPException(status_code=401, detail=invalid_detail)

def verify_access_code_from_request(request: VerifyAccessRequest) -> str:
    return request.accessCode or request.password or ""


def create_session_token(email: str, name: str, is_admin: bool) -> str:
    payload = {
        "email": email,
        "name": name,
        "is_admin": is_admin,
        "exp": datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS),
    }
    return pyjwt.encode(payload, SESSION_SECRET, algorithm="HS256")


def decode_session_token(token: str) -> Optional[dict]:
    if not token:
        return None
    try:
        return pyjwt.decode(token, SESSION_SECRET, algorithms=["HS256"])
    except Exception:
        return None


def verify_google_id_token(token_str: str) -> Optional[dict]:
    """
    Verify a Google ID token server-side.
    Logs the specific failure reason to stdout (visible in Railway logs)
    instead of silently returning None for every failure type.
    """
    if not GOOGLE_CLIENT_ID:
        print("[auth] GOOGLE_CLIENT_ID is not set on the server.")
        return None
    try:
        req = google_requests.Request()
        payload = google_id_token.verify_oauth2_token(token_str, req, GOOGLE_CLIENT_ID)
        if not payload.get("email_verified"):
            print(
                "[auth] Token verified but email not marked verified: "
                f"{payload.get('email')}"
            )
            return None
        return payload
    except ValueError as e:
        # This is the exception Google's library raises for: wrong audience
        # (Client ID mismatch), expired token, invalid signature, malformed token
        print(f"[auth] Google token verification failed: {e}")
        return None
    except Exception as e:
        print(f"[auth] Unexpected error verifying Google token: {e}")
        return None


def _approved_identity_from_token(token: str) -> dict:
    payload = decode_session_token(token)
    if not payload:
        raise HTTPException(
            status_code=401,
            detail="Session expired or invalid.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    email = str(payload.get("email") or "").lower().strip()
    if not email:
        raise HTTPException(
            status_code=401,
            detail="Session has no authenticated user.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    is_admin = email in ADMIN_EMAILS
    approved_record = _approved_users.get(email)
    if not is_admin and not approved_record:
        raise HTTPException(
            status_code=403,
            detail="User is pending approval or no longer approved.",
        )

    return {
        "user_id": email,
        "email": email,
        "name": str(
            (approved_record or {}).get("name")
            or payload.get("name")
            or ""
        ),
        "is_admin": is_admin,
        "auth_method": "google_session",
    }


async def require_approved_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
) -> dict:
    """Require a valid session belonging to a currently approved user."""
    if not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=401,
            detail="Bearer session token required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return _approved_identity_from_token(credentials.credentials)


async def require_admin_user(
    user: dict = Depends(require_approved_user),
) -> dict:
    """Require an approved user whose email is currently configured as admin."""
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admin access required.")
    return user


class CrawlRuntimeBudget:
    def __init__(
        self,
        max_runtime_ms: int,
        soft_timeout_buffer_ms: int,
        max_discovery_runtime_ms: int,
        max_detail_runtime_ms: int,
        *,
        total_runtime_limit_explicit: bool = False,
        detail_runtime_limit_explicit: bool = False,
    ):
        self.started_at = time.monotonic()
        self.discovery_started_at = self.started_at
        self.detail_started_at = None
        self.max_runtime_ms = int(max_runtime_ms)
        self.soft_timeout_buffer_ms = int(soft_timeout_buffer_ms)
        self.max_discovery_runtime_ms = int(max_discovery_runtime_ms)
        self.max_detail_runtime_ms = int(max_detail_runtime_ms)
        self.total_runtime_limit_explicit = bool(
            total_runtime_limit_explicit
        )
        self.detail_runtime_limit_explicit = bool(
            detail_runtime_limit_explicit
        )

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self.started_at) * 1000)

    def remaining_ms(self) -> int:
        return max(0, self.max_runtime_ms - self.elapsed_ms())

    def should_stop(self) -> bool:
        return self.elapsed_ms() >= self.max_runtime_ms

    def should_stop_detail_queue(self) -> bool:
        """Only explicit request limits may truncate the detail-page queue."""
        return self.total_runtime_limit_explicit and self.should_stop()

    def should_stop_soft(self) -> bool:
        return self.remaining_ms() <= self.soft_timeout_buffer_ms

    def discovery_elapsed_ms(self) -> int:
        return int((time.monotonic() - self.discovery_started_at) * 1000)

    def discovery_budget_exhausted(self) -> bool:
        return self.discovery_elapsed_ms() >= self.max_discovery_runtime_ms or self.should_stop_soft()

    def start_detail_phase(self):
        self.detail_started_at = time.monotonic()

    def detail_elapsed_ms(self) -> int:
        if self.detail_started_at is None:
            return 0
        return int((time.monotonic() - self.detail_started_at) * 1000)

    def detail_budget_exhausted(self) -> bool:
        # Kept for compatibility with older callers. Detail work is planned by
        # explicit page caps and protected by per-operation timeouts, never by
        # a phase-wide elapsed-time gate.
        return False

def runtime_status(runtime: CrawlRuntimeBudget) -> dict:
    return {
        "elapsedMs": runtime.elapsed_ms(),
        "remainingMs": runtime.remaining_ms(),
        "softStop": runtime.should_stop_soft(),
        "hardStop": runtime.should_stop(),
        "discoveryElapsedMs": runtime.discovery_elapsed_ms(),
        "detailElapsedMs": runtime.detail_elapsed_ms(),
    }

def runtime_stage_timeout_seconds(runtime: CrawlRuntimeBudget, stage: str = "detail") -> float:
    if stage == "detail":
        # Phase budgets must not starve planned detail/enrichment work. Keep a
        # stable per-operation timeout so a single hung render/model call fails
        # transparently while the remaining queue continues.
        return max(1.0, runtime.max_detail_runtime_ms / 1000)
    elif stage == "discovery":
        total_budget_ms = max(
            0,
            runtime.remaining_ms() - runtime.soft_timeout_buffer_ms,
        )
        stage_budget_ms = max(0, runtime.max_discovery_runtime_ms - runtime.discovery_elapsed_ms())
        budget_ms = min(total_budget_ms, stage_budget_ms)
        return max(1.0, budget_ms / 1000)
    else:
        return max(1.0, runtime.max_runtime_ms / 1000)


def request_field_was_explicitly_set(request, field_name: str) -> bool:
    fields_set = getattr(request, "model_fields_set", None)
    if fields_set is None:
        fields_set = getattr(request, "__fields_set__", set())
    return field_name in set(fields_set or set())


def update_runtime_diagnostics(diagnostics: CrawlDiagnostics, runtime: CrawlRuntimeBudget):
    diagnostics.runtimeElapsedMs = runtime.elapsed_ms()
    diagnostics.runtimeRemainingMs = runtime.remaining_ms()
    diagnostics.runtimeSoftStopTriggered = runtime.should_stop_soft()
    diagnostics.runtimeHardStopTriggered = runtime.should_stop()
    diagnostics.runtimeLimitReached = runtime.should_stop()
    runtime_reason = " ".join([
        str(diagnostics.partialReason or ""),
        str(diagnostics.stoppedStage or ""),
        str(diagnostics.detailStopReason or ""),
    ])
    detail_work_complete = bool(
        diagnostics.detailCompletionStatus == "complete"
        and diagnostics.detailPagesPlanned > 0
        and diagnostics.detailPagesAttempted >= diagnostics.detailPagesPlanned
        and diagnostics.detailPagesFailed == 0
    )
    diagnostics.runtimeStoppedExecution = bool(
        (
            diagnostics.partialResponse
            or diagnostics.detailStopSource
        )
        and re.search(
            r"runtime|time(?:d)? out|timeout",
            runtime_reason,
            re.IGNORECASE,
        )
        and not detail_work_complete
    )
    diagnostics.completionWasAffectedByRuntime = (
        diagnostics.runtimeStoppedExecution
    )
    diagnostics.runtimeReachedAfterCompletion = bool(
        diagnostics.runtimeLimitReached
        and detail_work_complete
        and not diagnostics.runtimeStoppedExecution
    )
    diagnostics.runtimeStopReason = (
        diagnostics.detailStopReason
        or diagnostics.partialReason
        if diagnostics.runtimeStoppedExecution
        else ""
    )


def candidate_rejection_category(
    candidate: CrawlProgrammeCandidate,
    skip_reason: str,
) -> str:
    flags = set(candidate.qualityFlags or [])
    reason = str(skip_reason or "").lower()
    if "non_award_short_course" in flags or "non-award short course" in reason:
        return "non_award_short_course"
    if "event" in reason or "open-day" in reason or "degree-show" in reason:
        return "event"
    if "category" in reason or "listing" in reason or "generic" in reason:
        return "category_or_listing"
    if "support" in reason or "enrichment" in reason:
        return "support_page"
    if "duplicate" in reason:
        return "duplicate"
    if "confidence" in reason:
        return "low_confidence"
    if reason:
        return "non_programme"
    return ""


def apply_candidate_frontend_semantics(
    candidates: list[CrawlProgrammeCandidate],
    detail_diagnostics: list[CrawlDetailExtractionDiagnostic],
    *,
    allow_non_award_short_courses: bool = False,
) -> None:
    tasks_by_url: dict[str, CrawlDetailExtractionDiagnostic] = {}
    for task in detail_diagnostics or []:
        task_url = task.resolvedUrl or task.candidateUrl or ""
        if task_url:
            tasks_by_url[normalise_crawl_url(task_url)] = task

    for candidate in candidates or []:
        raw_confidence = int(
            candidate.discoveryConfidence
            or candidate.confidence
            or 0
        )
        candidate.discoveryConfidence = raw_confidence
        eligibility = is_depth_one_eligible(
            candidate,
            allow_non_award_short_courses=allow_non_award_short_courses,
        )
        candidate.finalCandidateEligible = bool(eligibility.eligible)
        candidate.rejected = not eligibility.eligible
        candidate.programmeConfidence = (
            raw_confidence if eligibility.eligible else 0
        )
        candidate.rejectionConfidence = (
            max(80, raw_confidence) if candidate.rejected else 0
        )

        candidate_url = candidate.resolvedUrl or candidate.url or ""
        task = (
            tasks_by_url.get(normalise_crawl_url(candidate_url))
            if candidate_url
            else None
        )
        candidate.selectedForDetailExtraction = bool(
            task and task.selected
        )
        skip_reason = (
            task.skipReason
            if task and task.skipReason
            else eligibility.skipReason
        )
        candidate.skipReason = str(skip_reason or "")
        if candidate.rejected:
            candidate.rejectionCategory = candidate_rejection_category(
                candidate,
                candidate.skipReason,
            )
            candidate.rejectionReason = candidate.skipReason
            # Preserve the original score explicitly while keeping the legacy
            # confidence field honest for frontend/debug consumers.
            candidate.confidence = 0
        else:
            candidate.rejectionCategory = ""
            candidate.rejectionReason = ""
            candidate.confidence = raw_confidence


def derive_depth_one_status(
    *,
    extract_details: bool,
    diagnostics: CrawlDiagnostics,
    final_output_count: int,
) -> tuple[str, str]:
    if not extract_details:
        return "not_requested", "Depth-1 detail extraction was not requested."

    planned = int(diagnostics.detailPagesPlanned or 0)
    attempted = int(diagnostics.detailPagesAttempted or 0)
    succeeded = int(diagnostics.detailPagesSucceeded or 0)
    failed = int(diagnostics.detailPagesFailed or 0)
    fallbacks = int(diagnostics.baseFallbackRowsUsed or 0)
    dropped = int(diagnostics.rowsDroppedAfterCandidateDiscovery or 0)

    if planned <= 0:
        if diagnostics.partialResponse and diagnostics.failedStage:
            return (
                "failed",
                diagnostics.partialReason
                or f"Depth-1 failed during {diagnostics.failedStage}.",
            )
        return (
            "skipped",
            "No eligible programme detail candidates were available.",
        )
    if attempted <= 0:
        if final_output_count > 0 and dropped == 0:
            return (
                "partial_fields",
                "No planned detail pages were attempted; base rows were preserved.",
            )
        return "failed", "No planned detail pages were attempted and no fallback rows were available."
    if final_output_count <= 0:
        return "failed", "No final programme rows were available."
    if dropped > 0:
        return (
            "incomplete_rows",
            f"{dropped} row(s) were dropped after candidate discovery.",
        )
    if attempted < planned and (
        diagnostics.detailStopSource
        or diagnostics.runtimeStoppedExecution
    ):
        return (
            "partial_runtime_stop",
            diagnostics.detailStopReason
            or diagnostics.runtimeStopReason
            or f"Runtime stopped detail extraction after {attempted} of {planned} planned pages.",
        )
    if attempted < planned:
        return (
            "partial_fields",
            f"Attempted {attempted} of {planned} planned detail pages; base rows were preserved.",
        )
    if failed > 0 or fallbacks > 0:
        return (
            "complete_with_fallbacks",
            f"All rows were preserved; {fallbacks or failed} row(s) used seed/listing fallback data.",
        )
    return "complete", "All planned detail pages produced final records."


def build_frontend_diagnostics(
    *,
    extract_details: bool,
    candidates: list[CrawlProgrammeCandidate],
    diagnostics: CrawlDiagnostics,
    final_output_count: int,
    warnings: list[str],
) -> CrawlFrontendDiagnostics:
    depth_status, depth_reason = derive_depth_one_status(
        extract_details=extract_details,
        diagnostics=diagnostics,
        final_output_count=final_output_count,
    )
    row_preservation_complete = (
        diagnostics.rowPreservationStatus == "complete"
        or (
            diagnostics.rowPreservationStatus == "not_requested"
            and diagnostics.rowsDroppedAfterCandidateDiscovery == 0
            and final_output_count > 0
        )
    )
    if row_preservation_complete and diagnostics.rowPreservationStatus == "not_requested":
        diagnostics.rowPreservationStatus = "complete"
    diagnostics.depthOneStatus = depth_status
    diagnostics.depthOneStatusReason = depth_reason
    diagnostics.depthOneReady = bool(
        depth_status in {
            "complete",
            "complete_with_fallbacks",
            "partial_fields",
            "partial_runtime_stop",
        }
        and row_preservation_complete
        and diagnostics.depthOneReady
    )

    rejected = [candidate for candidate in candidates if candidate.rejected]
    short_rejected = [
        candidate for candidate in rejected
        if candidate.rejectionCategory == "non_award_short_course"
    ]
    non_programme_rejected = len(rejected) - len(short_rejected)
    compact_warnings = list(dict.fromkeys(
        str(warning) for warning in (warnings or []) if warning
    ))[:20]

    return CrawlFrontendDiagnostics(
        jobId=diagnostics.jobId,
        sourceType=diagnostics.sourceType,
        seedPageType=diagnostics.seedPageType,
        directDetailMode=diagnostics.directDetailMode,
        listingRequired=diagnostics.listingRequired,
        queueCounts=diagnostics.queueCounts,
        completionStatus=diagnostics.completionStatus,
        completionReasons=diagnostics.completionReasons,
        universalComplete=diagnostics.universalComplete,
        requestPacing=diagnostics.requestPacing,
        sourceProvenanceSummary=diagnostics.sourceProvenanceSummary,
        extractDetailsRequested=diagnostics.extractDetailsRequested,
        normalExtractionAttempted=diagnostics.normalExtractionAttempted,
        normalExtractionSucceeded=diagnostics.normalExtractionSucceeded,
        normalExtractionReturnedRows=(
            diagnostics.normalExtractionReturnedRows
        ),
        candidateFallbackRowsCreated=(
            diagnostics.candidateFallbackRowsCreated
        ),
        candidateDiscoveryAttempted=diagnostics.candidateDiscoveryAttempted,
        candidateDiscoveryOnly=diagnostics.candidateDiscoveryOnly,
        detailExtractionAttempted=diagnostics.detailExtractionAttempted,
        finalOutputSource=diagnostics.finalOutputSource,
        candidateCount=len(candidates or []),
        finalCandidateCount=sum(
            1 for candidate in candidates
            if candidate.finalCandidateEligible
        ),
        detailRunMode=diagnostics.detailRunMode,
        detailCapRequested=diagnostics.detailCapRequested,
        detailCapApplied=diagnostics.detailCapApplied,
        requestMaxRuntimeMs=diagnostics.requestMaxRuntimeMs,
        requestMaxDetailRuntimeMs=diagnostics.requestMaxDetailRuntimeMs,
        modelCallCapRequested=diagnostics.modelCallCapRequested,
        modelCallCapApplied=diagnostics.modelCallCapApplied,
        detailStopReason=diagnostics.detailStopReason,
        detailStopSource=diagnostics.detailStopSource,
        eligibleDetailCandidateCount=(
            diagnostics.eligibleDetailCandidateCount
        ),
        baseRowsCreated=diagnostics.baseRowsCreated,
        baseFallbackRowsUsed=diagnostics.baseFallbackRowsUsed,
        finalRowsReturned=diagnostics.finalRowsReturned,
        rowsDroppedAfterCandidateDiscovery=(
            diagnostics.rowsDroppedAfterCandidateDiscovery
        ),
        rowDropReasons=diagnostics.rowDropReasons,
        rowPreservationStatus=diagnostics.rowPreservationStatus,
        detailsPlanned=diagnostics.detailPagesPlanned,
        detailsAttempted=diagnostics.detailPagesAttempted,
        detailsSucceeded=diagnostics.detailPagesSucceeded,
        detailsFailed=diagnostics.detailPagesFailed,
        detailsSkipped=diagnostics.detailPagesSkipped,
        shortCoursesRejected=max(
            diagnostics.nonAwardShortCourseRejectedCount,
            len(short_rejected),
        ),
        nonProgrammeRejected=non_programme_rejected,
        enrichmentEnabled=diagnostics.enrichmentEnabled,
        enrichmentSkipped=diagnostics.enrichmentSkipped,
        enrichmentSkippedReason=diagnostics.enrichmentSkippedReason,
        enrichmentPagesPlanned=diagnostics.enrichmentPagesPlanned,
        enrichmentPagesRendered=diagnostics.enrichmentPagesRendered,
        enrichmentPagesParsed=diagnostics.enrichmentPagesParsed,
        enrichmentFieldsFilled=diagnostics.enrichmentFieldsFilled,
        runtimeStoppedExecution=diagnostics.runtimeStoppedExecution,
        completionWasAffectedByRuntime=(
            diagnostics.completionWasAffectedByRuntime
        ),
        depthOneStatus=depth_status,
        depthOneStatusReason=depth_reason,
        depthOneReady=diagnostics.depthOneReady,
        partial=diagnostics.partialResponse,
        partialReason=diagnostics.partialReason,
        warnings=compact_warnings,
    )


def build_depth_one_summary_payload(
    *,
    summary: Optional[CrawlDetailExtractionSummary] = None,
    diagnostics: Optional[CrawlDiagnostics] = None,
) -> dict:
    """Return the lightweight production summary shared by debug modes."""
    source = summary or diagnostics
    if source is None:
        return {}
    return {
        "jobId": getattr(source, "jobId", ""),
        "seedPageType": getattr(source, "seedPageType", ""),
        "directDetailMode": getattr(source, "directDetailMode", False),
        "listingRequired": getattr(source, "listingRequired", True),
        "queueCounts": getattr(source, "queueCounts", {}),
        "completionStatus": getattr(source, "completionStatus", "unknown"),
        "completionReasons": getattr(source, "completionReasons", []),
        "requestPacing": getattr(source, "requestPacing", {}),
        "detailRunMode": source.detailRunMode,
        "detailCapRequested": source.detailCapRequested,
        "detailCapApplied": source.detailCapApplied,
        "requestMaxRuntimeMs": source.requestMaxRuntimeMs,
        "requestMaxDetailRuntimeMs": source.requestMaxDetailRuntimeMs,
        "modelCallCapRequested": source.modelCallCapRequested,
        "modelCallCapApplied": source.modelCallCapApplied,
        "detailStopReason": source.detailStopReason,
        "detailStopSource": source.detailStopSource,
        "eligibleDetailCandidateCount": (
            source.eligibleDetailCandidateCount
        ),
        "baseRowsCreated": source.baseRowsCreated,
        "baseFallbackRowsUsed": source.baseFallbackRowsUsed,
        "finalRowsReturned": source.finalRowsReturned,
        "rowsDroppedAfterCandidateDiscovery": (
            source.rowsDroppedAfterCandidateDiscovery
        ),
        "rowDropReasons": source.rowDropReasons,
        "rowPreservationStatus": source.rowPreservationStatus,
        "depthOneStatus": getattr(source, "depthOneStatus", "not_requested"),
        "detailsPlanned": source.detailPagesPlanned,
        "detailsAttempted": source.detailPagesAttempted,
        "detailsSucceeded": source.detailPagesSucceeded,
        "detailsFailed": source.detailPagesFailed,
        "detailsSkipped": source.detailPagesSkipped,
        "detailSkippedReasons": source.detailSkippedReasons,
        "detailCompletionStatus": source.detailCompletionStatus,
        "enrichmentEnabled": source.enrichmentEnabled,
        "enrichmentSkipped": source.enrichmentSkipped,
        "enrichmentSkippedReason": source.enrichmentSkippedReason,
        "enrichmentPagesPlanned": source.enrichmentPagesPlanned,
        "enrichmentPagesRendered": source.enrichmentPagesRendered,
        "enrichmentPagesParsed": source.enrichmentPagesParsed,
    }


def mark_partial(
    diagnostics: CrawlDiagnostics,
    warnings: list[str],
    runtime: CrawlRuntimeBudget,
    stage: str,
    reason: str,
):
    diagnostics.partialResponse = True
    diagnostics.partialReason = reason
    diagnostics.stoppedStage = stage
    update_runtime_diagnostics(diagnostics, runtime)
    if reason and reason not in warnings:
        warnings.append(reason)


def _set_extra_field(record, field_name: str, value) -> None:
    try:
        setattr(record, field_name, value)
    except Exception:
        try:
            extra = getattr(record, "__pydantic_extra__", None)
            if isinstance(extra, dict):
                extra[field_name] = value
        except Exception:
            pass


def _record_to_dict(record) -> dict:
    if hasattr(record, "model_dump"):
        return record.model_dump()
    if isinstance(record, dict):
        return dict(record)
    return {}


def _row_primary_url(record, extraction_mode: str) -> str:
    if extraction_mode == "catalog":
        return str(getattr(record, "courseUrl", "") or "")
    return str(
        getattr(record, "url", "")
        or getattr(record, "programUrl", "")
        or getattr(record, "programmeUrl", "")
        or ""
    )


def _row_primary_name(record, extraction_mode: str) -> str:
    if extraction_mode == "catalog":
        return str(getattr(record, "courseName", "") or "")
    return str(
        getattr(record, "name", "")
        or getattr(record, "programName", "")
        or getattr(record, "programmeName", "")
        or ""
    )


def _candidate_url(candidate: CrawlProgrammeCandidate) -> str:
    return str(candidate.resolvedUrl or candidate.url or "")


def _candidate_name(candidate: CrawlProgrammeCandidate) -> str:
    return str(candidate.name or "")


def _candidate_lookup_key(name: str, url: str) -> tuple[str, str]:
    return (
        normalise_candidate_name(name or ""),
        normalise_crawl_url(url or ""),
    )


def build_direct_detail_candidate_from_seed(
    *,
    seed_url: str,
    page_title: str = "",
    page_type_reason: str = "",
    page_type_confidence: int = 0,
) -> CrawlProgrammeCandidate:
    title = " ".join(str(page_title or "").split()).strip()
    if not title:
        slug_words = _slug_to_words(_last_url_slug(seed_url))
        title = " ".join(word.capitalize() for word in slug_words)
    confidence = max(85, int(page_type_confidence or 0))
    return CrawlProgrammeCandidate(
        name=title,
        url=seed_url,
        resolvedUrl=seed_url,
        source="seed_detail",
        sourceUrl=seed_url,
        confidence=confidence,
        discoveryConfidence=confidence,
        candidateKind="programme_detail",
        routeKind="course_detail",
        urlKind="direct",
        reasons=[
            "seed page classified as programme_detail",
            page_type_reason or "direct detail seed",
        ],
        raw={
            "directDetailSeed": True,
            "discoveredFrom": seed_url,
            "pageTypeSource": "seed_page_classifier",
            "pageTypeReason": page_type_reason,
        },
    )


def ensure_direct_detail_seed_candidate(
    candidates: list[CrawlProgrammeCandidate],
    *,
    seed_url: str,
    page_title: str = "",
    page_type_reason: str = "",
    page_type_confidence: int = 0,
) -> tuple[list[CrawlProgrammeCandidate], bool]:
    seed_key = normalise_crawl_url(seed_url)
    for candidate in candidates or []:
        if normalise_crawl_url(_candidate_url(candidate)) == seed_key:
            candidate.candidateKind = candidate.candidateKind or "programme_detail"
            candidate.routeKind = candidate.routeKind or "course_detail"
            candidate.urlKind = candidate.urlKind or "direct"
            if "direct_detail_seed" not in (candidate.qualityFlags or []):
                candidate.qualityFlags = list(
                    dict.fromkeys(list(candidate.qualityFlags or []) + ["direct_detail_seed"])
                )
            return candidates, False
    direct_candidate = build_direct_detail_candidate_from_seed(
        seed_url=seed_url,
        page_title=page_title,
        page_type_reason=page_type_reason,
        page_type_confidence=page_type_confidence,
    )
    direct_candidate.qualityFlags = ["direct_detail_seed"]
    return [direct_candidate] + list(candidates or []), True


def populate_universal_job_queues(
    job: UniversalCrawlJob,
    *,
    seed_url: str,
    seed_classification: dict,
    candidates: list[CrawlProgrammeCandidate],
    next_sources: Optional[list[CrawlNextSourceCandidate]] = None,
    support_sources: Optional[list[CrawlSupportSourceCandidate]] = None,
) -> None:
    seed_type = str(seed_classification.get("pageType") or "unknown")
    job.enqueue(
        seed_url,
        page_type=seed_type,
        discovered_from="request_seed",
        reason=str(seed_classification.get("reason") or ""),
        source_phase="classification",
    )
    for candidate in candidates or []:
        url = _candidate_url(candidate)
        if not url:
            continue
        job.discovered_programme_candidates.append(
            {
                "name": _candidate_name(candidate),
                "url": url,
                "source": candidate.source,
                "sourceUrl": candidate.sourceUrl,
                "candidateKind": candidate.candidateKind,
                "routeKind": candidate.routeKind,
                "confidence": candidate.confidence,
            }
        )
        job.enqueue(
            url,
            page_type="programme_detail",
            discovered_from=(
                candidate.sourceUrl
                or (
                    "request_seed"
                    if candidate.source == "seed_detail"
                    else seed_url
                )
            ),
            anchor_text=_candidate_name(candidate),
            reason="programme candidate selected for detail queue",
            source_phase="listing",
            queue_name="detail_queue",
        )
    for source in next_sources or []:
        job.enqueue_classified_url(
            source.url,
            anchor_text=source.text,
            current_page_role=source.sourceKind,
            discovered_from=source.sourceUrl or seed_url,
            source_phase="pagination",
        )
    for source in support_sources or []:
        job.enqueue_classified_url(
            source.url,
            anchor_text=source.text,
            current_page_role=source.supportKind,
            discovered_from=source.sourceUrl or seed_url,
            source_phase="enrichment",
        )


def update_universal_diagnostics_from_job(
    diagnostics: CrawlDiagnostics,
    job: UniversalCrawlJob,
) -> None:
    payload = job.diagnostics_payload()
    diagnostics.jobId = job.job_id
    diagnostics.sourceType = job.source_type
    diagnostics.status = job.status
    diagnostics.phase = job.phase
    diagnostics.phaseTransitions = list(job.phase_transitions)
    diagnostics.queueCounts = job.queue_counts()
    diagnostics.listingQueueLength = len(job.listing_queue)
    diagnostics.paginationQueueLength = len(job.pagination_queue)
    diagnostics.detailQueueLength = len(job.detail_queue)
    diagnostics.enrichmentQueueLength = len(job.enrichment_queue)
    diagnostics.detailPagesQueued = len(job.detail_queue)
    diagnostics.enrichmentPagesQueued = len(job.enrichment_queue)
    diagnostics.universalJob = payload


def _critical_fields_for_mode(extraction_mode: str) -> list[str]:
    if extraction_mode == "catalog":
        return ["courseName", "courseUrl", "levelOfStudy"]
    return ["name", "url", "level"]


def compute_generic_field_coverage(
    rows: list,
    *,
    extraction_mode: str,
) -> tuple[dict, list[str]]:
    critical_fields = _critical_fields_for_mode(extraction_mode)
    optional_fields = (
        [
            "duration",
            "fees",
            "location",
            "modeOfStudy",
            "ucasEntryRequirements",
        ]
        if extraction_mode == "catalog"
        else [
            "universityName",
            "mode",
            "duration",
            "location",
            "fees",
            "entryRequirements",
            "englishRequirements",
            "intake_dates",
        ]
    )
    all_fields = critical_fields + optional_fields
    rows = list(rows or [])
    coverage = {}
    for field_name in all_fields:
        present = sum(
            1
            for row in rows
            if str(getattr(row, field_name, "") or "").strip()
        )
        coverage[field_name] = {
            "present": present,
            "missing": max(0, len(rows) - present),
            "coverage": (present / len(rows)) if rows else 0,
        }
    missing_critical = [
        field_name
        for field_name in critical_fields
        if coverage.get(field_name, {}).get("present", 0) < len(rows)
    ]
    return coverage, missing_critical


def apply_universal_row_provenance(
    rows: list,
    *,
    extraction_mode: str,
    seed_url: str,
    candidates: list[CrawlProgrammeCandidate],
    detail_diagnostics: list[CrawlDetailExtractionDiagnostic],
    direct_detail_mode: bool,
    page_type_source: str,
) -> dict:
    candidates_by_key = {}
    for candidate in candidates or []:
        key = _candidate_lookup_key(
            _candidate_name(candidate),
            _candidate_url(candidate),
        )
        candidates_by_key[key] = candidate
    diagnostics_by_url = {
        normalise_crawl_url(diagnostic.resolvedUrl or diagnostic.candidateUrl or ""): diagnostic
        for diagnostic in detail_diagnostics or []
        if diagnostic.resolvedUrl or diagnostic.candidateUrl
    }
    rows_with_detail = 0
    rows_with_listing = 0
    enrichment_url_count = 0
    for row in rows or []:
        row_url = _row_primary_url(row, extraction_mode)
        row_name = _row_primary_name(row, extraction_mode)
        candidate = candidates_by_key.get(
            _candidate_lookup_key(row_name, row_url)
        )
        if candidate is None and row_url:
            candidate = next(
                (
                    item for item in candidates or []
                    if normalise_crawl_url(_candidate_url(item))
                    == normalise_crawl_url(row_url)
                ),
                None,
            )
        diagnostic = diagnostics_by_url.get(normalise_crawl_url(row_url))
        detail_url = (
            (diagnostic.resolvedUrl or diagnostic.candidateUrl)
            if diagnostic
            else row_url
        )
        listing_url = (
            getattr(candidate, "sourceUrl", "")
            if candidate and candidate.source != "seed_detail"
            else seed_url
        )
        field_sources = {}
        enrichment_urls = []
        if diagnostic:
            field_sources = dict(diagnostic.fieldSources or {})
            enrichment_urls = [
                str(link.get("url") or link.get("canonicalUrlWithoutHash") or "")
                for link in (diagnostic.fieldEnrichmentLinks or [])
                if link.get("url") or link.get("canonicalUrlWithoutHash")
            ]
        _set_extra_field(row, "source_url", seed_url)
        _set_extra_field(row, "listing_url", listing_url or seed_url)
        _set_extra_field(row, "detail_url", detail_url or row_url or seed_url)
        _set_extra_field(row, "enrichment_urls", list(dict.fromkeys(enrichment_urls)))
        _set_extra_field(row, "field_sources", field_sources)
        _set_extra_field(
            row,
            "discovered_from",
            (
                getattr(candidate, "sourceUrl", "")
                or getattr(candidate, "source", "")
                or "seed"
            )
            if candidate
            else "seed",
        )
        _set_extra_field(row, "page_type_source", page_type_source)
        _set_extra_field(
            row,
            "quality_flags",
            list(getattr(candidate, "qualityFlags", []) or []) if candidate else [],
        )
        _set_extra_field(row, "direct_detail_mode", bool(direct_detail_mode))
        if detail_url:
            rows_with_detail += 1
        if listing_url:
            rows_with_listing += 1
        enrichment_url_count += len(enrichment_urls)
    return {
        "rowsWithListingUrl": rows_with_listing,
        "rowsWithDetailUrl": rows_with_detail,
        "enrichmentUrlReferences": enrichment_url_count,
        "directDetailMode": bool(direct_detail_mode),
        "pageTypeSource": page_type_source,
    }


def update_universal_completeness(
    diagnostics: CrawlDiagnostics,
    *,
    rows: list,
    extraction_mode: str,
    expected_rows: Optional[int] = None,
) -> None:
    rows = list(rows or [])
    coverage, missing_critical = compute_generic_field_coverage(
        rows,
        extraction_mode=normalize_extraction_mode(extraction_mode),
    )
    diagnostics.fieldsCoverage = coverage
    diagnostics.missingCriticalFields = missing_critical
    diagnostics.expectedRows = expected_rows
    diagnostics.rowsOutput = len(rows)
    diagnostics.listingPagesFetched = 1 if diagnostics.seedPageType else 0
    diagnostics.detailPagesFetched = diagnostics.detailPagesAttempted
    diagnostics.enrichmentPagesFetched = diagnostics.enrichmentPagesRendered
    diagnostics.stoppedByRuntimeBudget = bool(
        diagnostics.runtimeStoppedExecution
        or diagnostics.runtimeLimitReached
        or diagnostics.detailStopReason == "max_runtime_ms_exceeded"
    )
    diagnostics.stoppedByCap = bool(
        diagnostics.detailRunMode == "capped"
        and diagnostics.detailCapApplied
        and (
            diagnostics.detailPagesPlanned > diagnostics.detailCapApplied
            or diagnostics.eligibleDetailCandidateCount > diagnostics.detailCapApplied
        )
    )
    reasons: list[str] = []
    if not rows:
        status = "failed"
        reasons.append("no final rows returned")
    elif diagnostics.stoppedByRuntimeBudget:
        status = "partial"
        reasons.append("runtime budget stopped planned work")
    elif diagnostics.stoppedByCap:
        status = "partial"
        reasons.append("page/detail cap limited planned work")
    elif diagnostics.detailPagesFailed > 0:
        status = "partial"
        reasons.append("one or more detail pages failed")
    elif diagnostics.detailPagesPlanned and diagnostics.detailPagesAttempted < diagnostics.detailPagesPlanned:
        status = "partial"
        reasons.append("not all queued detail pages were attempted")
    elif expected_rows is not None and len(rows) < expected_rows:
        status = "partial"
        reasons.append("rows output lower than expected count")
    elif expected_rows is None:
        status = "unknown"
        reasons.append("expected row count is unknown")
    else:
        status = "complete"
        reasons.append("expected row count reconciled")
    if missing_critical and rows:
        reasons.append(
            "missing critical field(s): " + ", ".join(missing_critical)
        )
        if status == "complete":
            status = "partial"
    diagnostics.completionStatus = status
    diagnostics.universalComplete = status == "complete"
    diagnostics.partial = status == "partial"
    diagnostics.completionReasons = list(dict.fromkeys(reasons))


def build_extraction_response_meta(
    *,
    route_name: str = "",
    handler_name: str = "",
    source_seed_url: str,
    canonical_seed_url: str,
    extraction_mode: str,
    extract_details_requested: bool,
    debug_requested: bool,
    partial: bool,
    catalog_rows: Optional[list] = None,
    programmes: Optional[list] = None,
    candidate_count: Optional[int] = None,
    started_at: datetime,
    started_monotonic: float,
) -> ExtractionResponseMeta:
    completed_at = datetime.now(timezone.utc)
    catalog_row_count = (
        len(catalog_rows or [])
        if extraction_mode == "catalog"
        else 0
    )
    programme_count = (
        len(programmes or [])
        if extraction_mode == "audit"
        else 0
    )
    row_count = (
        catalog_row_count
        if extraction_mode == "catalog"
        else programme_count
    )
    return ExtractionResponseMeta(
        routeName=route_name,
        handlerName=handler_name,
        sourceSeedUrl=source_seed_url,
        canonicalSeedUrl=canonical_seed_url or source_seed_url,
        extractionMode=extraction_mode,
        extractDetailsRequested=bool(extract_details_requested),
        debugRequested=bool(debug_requested),
        partial=bool(partial),
        rowCount=row_count,
        catalogRowCount=catalog_row_count,
        programmeCount=programme_count,
        candidateCount=(
            max(0, int(candidate_count))
            if candidate_count is not None
            else 0
        ),
        startedAt=started_at.isoformat(),
        completedAt=completed_at.isoformat(),
        runtimeMs=max(
            0,
            int((time.monotonic() - started_monotonic) * 1000),
        ),
        backendPatch=TERMINAL_CANDIDATE_FALLBACK_PATCH,
    )


def build_response_contract_audit(
    *,
    route_name: str,
    request_url: str,
    extraction_mode: str,
    debug_requested: bool,
    extract_details_requested: bool,
    catalog_rows: Optional[list] = None,
    programmes: Optional[list] = None,
    programs: Optional[list] = None,
    candidates: Optional[list[CrawlProgrammeCandidate]] = None,
    candidate_count: Optional[int] = None,
    final_candidate_count: Optional[int] = None,
    candidate_discovery_attempted: Optional[bool] = None,
    normal_extraction_attempted: bool = False,
    normal_rows_before_parsing: int = 0,
    normal_rows_after_parsing: int = 0,
    candidate_fallback_attempted: bool = False,
    candidate_fallback_rows_created: int = 0,
    base_rows_created: int = 0,
    detail_pages_planned: int = 0,
    detail_pages_attempted: int = 0,
    detail_pages_succeeded: int = 0,
    detail_rows_created: int = 0,
    merged_rows_created: int = 0,
    base_fallback_rows_used: int = 0,
    final_output_source: str = "",
) -> ResponseContractAudit:
    """Capture the final row lifecycle immediately before serialization."""
    catalog_rows = list(catalog_rows or [])
    programmes = list(programmes or [])
    programs = list(programs or [])
    candidates = list(candidates or [])
    discovered_count = (
        max(0, int(candidate_count))
        if candidate_count is not None
        else len(candidates)
    )
    if final_candidate_count is None:
        final_candidate_count = sum(
            1
            for candidate in candidates
            if bool(getattr(candidate, "finalCandidateEligible", False))
        )
        if candidates and final_candidate_count == 0:
            final_candidate_count = len(candidates)
    row_count = (
        len(catalog_rows)
        if extraction_mode == "catalog"
        else len(programmes or programs)
    )
    if candidate_discovery_attempted is None:
        candidate_discovery_attempted = bool(
            candidates or discovered_count or candidate_fallback_attempted
        )
    return ResponseContractAudit(
        routeName=route_name,
        requestUrl=request_url,
        extractionMode=extraction_mode,
        debugRequested=bool(debug_requested),
        extractDetailsRequested=bool(extract_details_requested),
        candidateDiscoveryAttempted=bool(candidate_discovery_attempted),
        programmeCandidatesFound=discovered_count,
        finalCandidatesFound=max(0, int(final_candidate_count or 0)),
        normalExtractionAttempted=bool(normal_extraction_attempted),
        normalExtractionRowsBeforeParsing=max(
            0,
            int(normal_rows_before_parsing or 0),
        ),
        normalExtractionRowsAfterParsing=max(
            0,
            int(normal_rows_after_parsing or 0),
        ),
        normalExtractionRowsCreated=max(
            0,
            int(normal_rows_after_parsing or 0),
        ),
        candidateFallbackAttempted=bool(candidate_fallback_attempted),
        candidateFallbackRowsCreated=max(
            0,
            int(candidate_fallback_rows_created or 0),
        ),
        baseRowsCreated=max(0, int(base_rows_created or 0)),
        detailPagesPlanned=max(0, int(detail_pages_planned or 0)),
        detailPagesAttempted=max(0, int(detail_pages_attempted or 0)),
        detailPagesSucceeded=max(0, int(detail_pages_succeeded or 0)),
        detailRowsCreated=max(0, int(detail_rows_created or 0)),
        mergedRowsCreated=max(0, int(merged_rows_created or 0)),
        baseFallbackRowsUsed=max(
            0,
            int(base_fallback_rows_used or 0),
        ),
        catalogRowsBeforeReturn=len(catalog_rows),
        programmesBeforeReturn=len(programmes),
        programsBeforeReturn=len(programs),
        responseMetaRowCount=row_count,
        finalOutputSource=final_output_source,
    )


def build_empty_partial_crawl_response(
    seed_url: str,
    canonical_seed_url: str,
    extraction_mode: str,
    diagnostics: CrawlDiagnostics,
    warnings: list[str],
    runtime: CrawlRuntimeBudget,
    stage: str,
    reason: str,
    model_used: str = "",
    extract_details: bool = True,
    debug_requested: bool = False,
    started_at: Optional[datetime] = None,
) -> CrawlResponse:
    mark_partial(
        diagnostics=diagnostics,
        warnings=warnings,
        runtime=runtime,
        stage=stage,
        reason=reason,
    )

    final_warning = (
        "Partial response returned with structured diagnostics because the "
        "requested crawl did not complete."
    )
    if final_warning not in warnings:
        warnings.append(final_warning)

    frontend_diagnostics = build_frontend_diagnostics(
        extract_details=extract_details,
        candidates=[],
        diagnostics=diagnostics,
        final_output_count=0,
        warnings=warnings,
    )
    (
        _partial_programmes,
        _partial_catalog_rows,
        partial_response_fields,
        _partial_terminal_info,
    ) = finalize_extraction_response(
        route_name="/crawl",
        handler_name="crawl",
        request_url=seed_url,
        canonical_seed_url=canonical_seed_url,
        extraction_mode=extraction_mode,
        extract_details_requested=extract_details,
        debug_requested=debug_requested,
        partial=True,
        extracted_programmes=[],
        extracted_catalog_rows=[],
        candidates=[],
        warnings=warnings,
        started_at=started_at or datetime.now(timezone.utc),
        started_monotonic=runtime.started_at,
        normal_extraction_attempted=(
            diagnostics.normalExtractionAttempted
        ),
        candidate_discovery_attempted=(
            diagnostics.candidateDiscoveryAttempted
        ),
        candidate_count=diagnostics.programmeCandidateCount,
        final_candidate_count=diagnostics.finalCandidateCount,
        apply_terminal_fallback=False,
        final_output_source="partial_structured_response",
    )

    return CrawlResponse(
        seedUrl=seed_url,
        programmeCandidates=[],
        discoveredProgrammeCount=0,
        debugProgrammeCandidateCount=0,
        phase1CandidateCount=0,
        diagnostics=diagnostics,
        warnings=warnings,
        modelUsed=model_used,
        source="depth-1 partial structured response",
        debug=True,
        partialReason=diagnostics.partialReason,
        depthOneStatus=frontend_diagnostics.depthOneStatus,
        depthOneStatusReason=frontend_diagnostics.depthOneStatusReason,
        depthOneReady=frontend_diagnostics.depthOneReady,
        frontendDiagnostics=frontend_diagnostics,
        debugFilteredLinks=[],
        debugRejectedLinks=[],
        debugSearchForms=[],
        debugInputs=[],
        debugButtons=[],
        debugCapturedApis=[],
        debugEmbeddedJsonHints=[],
        debugProgrammeTextBlocks=[],
        debugProgrammeCandidates=[],
        debugNextSourceCandidates=[],
        debugSupportSourceCandidates=[],
        debugSourceDiscovery=None,
        debugSourcePageCandidates=[],
        debugProgrammeCandidateQuality=None,
        debugDetailExtraction=None,
        debugDetailExtractions=[],
        debugApiListingCandidates=[],
        debugSearchApiReplay=[],
        **partial_response_fields,
    )


def compact_debug_arrays_for_partial_response(
    diagnostics: CrawlDiagnostics,
    debug_rejected_links: list,
    debug_source_page_candidates: list,
    debug_next_source_candidates: list,
    debug_support_source_candidates: list,
    debug_programme_candidates: list,
    debug_detail_extractions: list,
    debug_api_listing_candidates: list,
    debug_search_api_replay: list,
) -> tuple[list, list, list, list, list, list, list, list]:
    """
    Reduce debug payload size for partial/runtime-limited responses.
    """
    if not diagnostics.partialResponse:
        return (
            debug_rejected_links,
            debug_source_page_candidates,
            debug_next_source_candidates,
            debug_support_source_candidates,
            debug_programme_candidates,
            debug_detail_extractions,
            debug_api_listing_candidates,
            debug_search_api_replay,
        )

    return (
        debug_rejected_links[:25],
        debug_source_page_candidates[:25],
        debug_next_source_candidates[:50],
        debug_support_source_candidates[:50],
        debug_programme_candidates[:50],
        debug_detail_extractions[:25],
        debug_api_listing_candidates[:25],
        debug_search_api_replay[:25],
    )

# ---------------------------------------------------------------------------
# Network capture helpers
# ---------------------------------------------------------------------------

def is_vendor_or_asset_response(url: str, content_type: str = "") -> bool:
    """Reject bundled/vendor assets before any course/API scoring happens."""
    lower_url = (url or "").lower()
    lower_type = (content_type or "").lower()

    if CAPTURE_SKIP_PATTERNS.search(lower_url) or CAPTURE_VENDOR_JS_PATTERNS.search(lower_url):
        return True

    # Plain JavaScript bundles are almost never structured course APIs.
    # Real JSON endpoints should use JSON content-types or parse as JSON later.
    if ("javascript" in lower_type or lower_url.endswith(".js")) and "json" not in lower_type:
        return True

    return False

def should_capture_response(url: str, content_type: str) -> bool:
    """Decide whether a network response is worth inspecting for structured program data."""
    if is_vendor_or_asset_response(url, content_type):
        return False

    lower_type = (content_type or "").lower()
    lower_url = (url or "").lower()

    is_json_type = "json" in lower_type or "graphql" in lower_url
    is_html_doc = "text/html" in lower_type
    url_looks_relevant = bool(CAPTURE_URL_PATTERNS.search(lower_url))

    # Capture JSON/GraphQL when URL looks relevant.
    if is_json_type and url_looks_relevant:
        return True

    # Capture same relevant HTML documents. They are handled carefully later and
    # should not be allowed to outrank the primary page content unless they score well.
    if is_html_doc and url_looks_relevant:
        return True

    return False

def score_captured_body(url: str, body: str, content_type: str = "") -> tuple[int, bool]:
    """
    Score a captured response for genuine program-data relevance.

    Important: word matches alone are not enough for a strong signal. Strong
    captured data must be parsed JSON with program-like records, or an exact
    same-page HTML document with course-detail evidence.
    """
    if is_vendor_or_asset_response(url, content_type):
        return -100, False

    lower_body = (body or "").lower()
    lower_url = (url or "").lower()
    lower_type = (content_type or "").lower()
    stripped = (body or "").strip()

    if not stripped or len(stripped) < 50:
        return -100, False

    score = 0
    has_strong_signal = False

    is_jsonish = "json" in lower_type or stripped.startswith("{") or stripped.startswith("[")
    is_html = stripped.startswith("<!doctype") or stripped.startswith("<html") or "text/html" in lower_type

    parsed = None
    if is_jsonish:
        try:
            parsed = json.loads(stripped)
        except Exception:
            parsed = None

    if parsed is not None:
        programs = extract_programs_from_json(parsed, source_url=url)
        program_count = len(programs)
        score += min(program_count * 20, 160)
        if program_count >= 1:
            has_strong_signal = True

        # Repeated structured fields are meaningful only inside JSON.
        key_hits = sum(1 for kw in [
            "coursetitle", "programmetitle", "programname", "coursename",
            "awardtitle", "studyLevel", "qualification", "duration",
            "intake", "tuition", "campus", "faculty", "department",
        ] if kw.lower() in lower_body)
        score += key_hits * 8

        if isinstance(parsed, list):
            score += min(len(parsed), 50)
        elif isinstance(parsed, dict):
            score += 10
    elif is_html:
        # HTML responses can be useful, but they are not "API" records. Keep them
        # only if they contain strong course-detail evidence.
        detail_hits = sum(1 for kw in [
            "course overview", "entry requirements", "fees and funding",
            "tuition", "duration", "intake", "study mode", "modules",
            "course structure", "ba (hons)", "bsc", "msc", "apply now",
        ] if kw in lower_body)
        score += detail_hits * 10
        if detail_hits >= 4 and re.search(r"/(course|courses|programme|programmes|program|programs)/", lower_url):
            has_strong_signal = True
        # But full HTML should never outrank parsed JSON/program records.
        score = min(score, 55)
    else:
        # Plain text should be treated as weak unless extremely explicit.
        keyword_hits = sum(1 for kw in ["course", "programme", "program", "degree", "tuition", "duration", "intake"] if kw in lower_body)
        score += keyword_hits * 4

    if re.search(r"/(api|graphql|search|course|courses|programme|programmes|programs|catalog|catalogue)/", lower_url):
        score += 12

    # Word-only evidence is not strong.
    if score < 25:
        has_strong_signal = False

    return score, has_strong_signal

def extract_programs_from_json(data, source_url: str = "") -> List[CapturedProgram]:
    """
    Walk a JSON structure and extract any records that look like programs.
    Handles nested arrays and objects up to 3 levels deep.
    """
    programs = []

    def walk(node, depth=0):
        if depth > 4 or len(programs) >= 500:
            return

        if isinstance(node, list):
            for item in node:
                walk(item, depth + 1)

        elif isinstance(node, dict):
            # Check if this dict looks like a program record
            lower_keys = {k.lower(): v for k, v in node.items()}

            name = ""
            for key in JSON_PROGRAM_NAME_KEYS:
                val = lower_keys.get(key)
                if isinstance(val, str) and 3 < len(val) < 200:
                    name = val
                    break

            url = ""
            for key in JSON_PROGRAM_URL_KEYS:
                val = lower_keys.get(key)
                if isinstance(val, str) and ("/" in val or val.startswith("http")):
                    url = val
                    break

            # Only keep if we found a name that looks like a program
            if name:
                has_degree_signal = any(
                    abbr in name.lower()
                    for abbr in ["bsc", "ba ", "msc", "ma ", "mba", "phd",
                                 "bachelor", "master", "diploma", "certificate",
                                 "degree", "llb", "beng"]
                )
                has_program_signal = any(
                    kw in name.lower()
                    for kw in ["course", "programme", "program", "study"]
                )

                if has_degree_signal or has_program_signal or len(programs) < 5:
                    # Resolve relative URLs
                    if url and not url.startswith("http") and source_url:
                        from urllib.parse import urljoin
                        url = urljoin(source_url, url)

                    level_raw = str(lower_keys.get("level", "") or
                                    lower_keys.get("studylevel", "") or
                                    lower_keys.get("qualification", "") or "")
                    level = normalise_level(level_raw)

                    # Collect any other useful metadata
                    extra = {}
                    for meta_key in ["award", "qualification", "department", "faculty",
                                     "school", "mode", "duration", "campus", "location",
                                     "intakedate", "intake", "startdate", "fees",
                                     "tuition", "ielts"]:
                        val = lower_keys.get(meta_key)
                        if val and isinstance(val, (str, int, float)):
                            extra[meta_key] = str(val)

                    programs.append(CapturedProgram(
                        name=name,
                        url=url,
                        level=level,
                        extra=extra,
                    ))
            else:
                # No name found at this level - recurse into values
                for v in node.values():
                    walk(v, depth + 1)

    walk(data)
    return programs

NON_DEGREE_MASTER_MARKETING_RE = re.compile(
    r"\b(from beginner to master|masterclass|master your|master the basics|"
    r"beginner to master|professional mastery)\b",
    re.IGNORECASE,
)
POSTGRADUATE_CERTIFICATE_RE = re.compile(
    r"\b(pgcert|pgdip|postgraduate certificate|postgraduate diploma|"
    r"graduate certificate|graduate diploma)\b",
    re.IGNORECASE,
)
MASTERS_AWARD_EVIDENCE_RE = re.compile(
    r"\b(msc|mba|mres|mphil|llm|meng)\b|"
    r"(?<![a-z])ma(?![a-z])|"
    r"\bmaster['’]?s degree\b|\bmaster of\b|"
    r"\bpostgraduate taught\b|\blevel 7\b|"
    r"\b180\s+(?:uk\s+)?credits?\b",
    re.IGNORECASE,
)
AWARD_BEARING_QUALIFICATION_RE = re.compile(
    r"\b(ba|bsc|beng|bba|bcomm|llb|bed|barch|msc|mba|mres|mphil|"
    r"llm|meng|phd|dphil|dba|edd|fda|fdsc|hnd|hnc|pgcert|pgdip)\b|"
    r"(?<![a-z])ma(?![a-z])|"
    r"\b(bachelor['’]?s degree|master['’]?s degree|master of|doctorate|"
    r"foundation degree|certificate in higher education|"
    r"postgraduate certificate|postgraduate diploma|degree programme)\b",
    re.IGNORECASE,
)
NON_AWARD_SHORT_COURSE_URL_RE = re.compile(
    r"/(?:study/)?short-courses?(?:/|$)",
    re.IGNORECASE,
)
NON_AWARD_SHORT_COURSE_TITLE_RE = re.compile(
    r"^(?:from beginner to master:|get started with|go further with|propel your)\b|"
    r"\b(?:digital skills short course|short course|adult short courses?)\b",
    re.IGNORECASE,
)
NON_AWARD_SHORT_COURSE_CONTENT_RE = re.compile(
    r"\b(session one|session two|one day|half day|workshop|adult short courses?|"
    r"course for adults 18\+)\b",
    re.IGNORECASE,
)
SMALL_WORKSHOP_PRICE_RE = re.compile(
    r"\bprice\s*:\s*(?:£|GBP|€|EUR|\$|USD)\s*\d{1,4}(?:[.,]\d{2})?\b",
    re.IGNORECASE,
)


def classify_non_award_short_course(
    title: str = "",
    url: str = "",
    content: str = "",
) -> tuple[bool, list[str]]:
    """
    Identify non-award workshops/training without treating real certificates as
    short courses merely because they are not bachelor's/master's degrees.
    """
    title_text = " ".join(str(title or "").split()).strip()
    url_text = str(url or "")
    content_text = " ".join(str(content or "").split()).strip()
    combined = f"{title_text}\n{url_text}\n{content_text}"
    reasons: list[str] = []

    if NON_AWARD_SHORT_COURSE_URL_RE.search(url_text):
        reasons.append("short-course URL route")
    if NON_AWARD_SHORT_COURSE_TITLE_RE.search(title_text):
        reasons.append("non-award short-course marketing title")

    content_signals = list({
        match.group(0).lower()
        for match in NON_AWARD_SHORT_COURSE_CONTENT_RE.finditer(content_text)
    })
    if content_signals:
        reasons.append(
            "short workshop/session structure: "
            + ", ".join(sorted(content_signals)[:4])
        )
    if SMALL_WORKSHOP_PRICE_RE.search(content_text):
        reasons.append("small standalone workshop price")

    award_evidence = bool(AWARD_BEARING_QUALIFICATION_RE.search(combined))
    explicit_route_or_title = bool(
        NON_AWARD_SHORT_COURSE_URL_RE.search(url_text)
        or NON_AWARD_SHORT_COURSE_TITLE_RE.search(title_text)
    )
    content_only_rejection = bool(
        len(content_signals) >= 2
        or (content_signals and SMALL_WORKSHOP_PRICE_RE.search(content_text))
    )
    rejected = bool(
        explicit_route_or_title
        or (content_only_rejection and not award_evidence)
    )
    return rejected, reasons


def normalise_level(raw: str) -> str:
    """Map raw level strings to our standard level values."""
    lower = str(raw or "").lower()
    if not lower:
        return ""

    has_undergraduate_path = bool(re.search(r"(^|/)undergraduate(/|$)", lower))
    has_postgraduate_path = bool(re.search(r"(^|/)postgraduate(/|$)", lower))

    doctorate_re = re.compile(r"\b(phd|dphil|dba|doctorate|doctoral)\b|programmeresearch", re.IGNORECASE)
    uk_undergraduate_honours_re = re.compile(
        r"\b(ma|ba|bsc|bba|llb|beng)\s*(\((hons|honours)\)|honours\b)|"
        r"\bmeng\b",
        re.IGNORECASE,
    )
    bachelor_re = re.compile(
        r"\b(bsc|ba|beng|bba|llb|bed|barch|bcomm)\b|"
        r"\bbachelor'?s?\b|\bundergraduate\b|\bug\b",
        re.IGNORECASE,
    )

    if doctorate_re.search(lower):
        return "PhD / Doctorate"

    if POSTGRADUATE_CERTIFICATE_RE.search(lower):
        return "Certificate / Diploma"

    if has_undergraduate_path:
        if MASTERS_AWARD_EVIDENCE_RE.search(lower):
            return "Master's"
        if uk_undergraduate_honours_re.search(lower) or bachelor_re.search(lower):
            return "Bachelor's"

    if bachelor_re.search(lower):
        return "Bachelor's"

    explicit_level = lower.strip(" .:/_-")
    if (
        explicit_level in {"master", "masters", "master's", "masters degree"}
        or MASTERS_AWARD_EVIDENCE_RE.search(lower)
    ) and not (
        NON_DEGREE_MASTER_MARKETING_RE.search(lower)
        and not MASTERS_AWARD_EVIDENCE_RE.search(lower)
    ):
        return "Master's"

    if has_postgraduate_path and re.search(
        r"\b(degree|programme|program|course)\b",
        lower,
    ) and MASTERS_AWARD_EVIDENCE_RE.search(lower):
        return "Master's"

    if re.search(r"\bfoundation\b|\baccess\b", lower):
        return "Foundation"

    if re.search(r"\b(diploma|certificate|hnd|hnc|du|diu|fq)\b", lower):
        return "Certificate / Diploma"

    return ""


def infer_level_from_source_path(value: str) -> str:
    """
    Infer level from programme-listing/source path tokens, not hostnames.
    Old CMS paths often encode listing type with compact segments such as UP2.
    """
    if not value:
        return ""

    try:
        parsed = urlparse(str(value))
        path_text = unquote(parsed.path or str(value))
    except Exception:
        path_text = str(value)

    lower = path_text.lower()
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", lower) if tok]

    if any(tok in {"pdp", "pdp2"} for tok in tokens):
        return "PhD"
    if re.search(r"\b(phd|ph\.?\s*d\.?|doctoral|doctorate|research[-\s]+degrees?)\b", lower):
        return "PhD"
    if re.search(r"\b(phd|doctoral|doctorate)[-\s]+program(me)?s?\b", lower):
        return "PhD"
    if re.search(r"\bdoctorate[-\s]+programmes?\b", lower):
        return "PhD"

    if any(tok in {"mp", "mp2"} for tok in tokens):
        return "Master's"
    if re.search(r"\bmasters?[-\s]+program(me)?s?\b", lower):
        return "Master's"
    if re.search(r"\bpostgraduate[-\s]+taught\b", lower):
        return "Master's"

    if any(tok in {"up", "up2"} for tok in tokens):
        return "Bachelor's"
    if re.search(r"\bundergraduate[-\s]+program(me)?s?\b", lower):
        return "Bachelor's"

    return ""


def infer_level_from_listing_context(
    title: str = "",
    candidate_url: str = "",
    source_url: str = "",
    parent_context: str = "",
) -> str:
    """
    Infer level from source/listing context when the programme title itself is silent.
    """
    for value in [source_url, candidate_url, parent_context]:
        inferred = infer_level_from_source_path(value)
        if inferred:
            return inferred
    return ""


def merge_candidate_level(
    explicit_level: str,
    title: str = "",
    candidate_url: str = "",
    source_url: str = "",
    parent_context: str = "",
    candidate_kind: str = "",
    route_kind: str = "",
) -> str:
    """
    Keep title/URL-derived levels first; use listing context only for true candidates.
    """
    explicit = str(explicit_level or "").strip()
    if explicit:
        return explicit

    if candidate_kind and candidate_kind not in {"programme_detail", "programme_record_api"}:
        return ""
    if route_kind and route_kind not in {"course_detail", "api_programme_record"}:
        return ""

    return infer_level_from_listing_context(
        title=title,
        candidate_url=candidate_url,
        source_url=source_url,
        parent_context=parent_context,
    )

# ---------------------------------------------------------------------------
# Extraction helpers
# ---------------------------------------------------------------------------

def _normalise_for_match(value: str) -> str:
    import re

    value = str(value or "").lower()
    value = re.sub(r"https?://", "", value)
    value = re.sub(r"www\.", "", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())

def _source_slug_keywords(source_url: str) -> list[str]:
    slug = _last_url_slug(source_url)
    words = _slug_to_words(slug)

    ignored = {
        "ba", "bsc", "beng", "bba", "ma", "msc", "mba", "phd", "hons",
        "honours", "degree", "course", "courses", "program", "programme",
        "programmes", "with", "and", "in", "of", "the", "for", "a", "an"
    }

    return [word for word in words if word not in ignored and len(word) >= 3]

def enforce_single_program_for_detail_page(
    programs: list,
    source_url: str,
    markdown: str,
    page_type: str,
) -> tuple[list, bool]:
    """
    If a detail page accidentally returns multiple programmes, keep the best source match.

    Returns:
    - filtered programs
    - True if filtering happened
    """

    if page_type != "detail":
        return programs, False

    if not isinstance(programs, list) or len(programs) <= 1:
        return programs, False

    source_norm = _normalise_for_match(source_url)
    source_path = _normalise_url_path(source_url).rstrip("/")
    slug_keywords = _source_slug_keywords(source_url)
    markdown_head = (markdown or "")[:6000].lower()

    def score_program(program: dict) -> int:
        if not isinstance(program, dict):
            return -999

        score = 0

        name = str(program.get("name") or "")
        url = str(program.get("url") or "")
        name_norm = _normalise_for_match(name)
        url_norm = _normalise_for_match(url)

        if url:
            candidate_path = _normalise_url_path(url).rstrip("/")
            if candidate_path and candidate_path == source_path:
                score += 120
            elif source_path and candidate_path and (candidate_path in source_path or source_path in candidate_path):
                score += 70

        if url_norm and source_norm and (url_norm in source_norm or source_norm in url_norm):
            score += 60

        if name and name.lower() in markdown_head:
            score += 50

        if slug_keywords:
            keyword_hits = sum(1 for keyword in slug_keywords if keyword in name_norm)
            score += keyword_hits * 15

            if keyword_hits >= max(1, min(3, len(slug_keywords))):
                score += 40

        # Prefer records with useful detail fields.
        useful_fields = [
            "duration",
            "intake_dates",
            "fee_international",
            "fee_domestic",
            "currency",
            "entry_requirements_general",
            "entry_ielts",
            "description",
        ]

        for field in useful_fields:
            if str(program.get(field) or "").strip():
                score += 3

        return score

    best_program = max(programs, key=score_program)

    return [best_program], True

def is_security_challenge_text(text: str) -> bool:
    """Detect Cloudflare/security challenge pages before sending content to the model."""
    lower = (text or "").lower()
    if not lower:
        return False

    signals = [
        "performing security verification",
        "verify you are human",
        "checking if the site connection is secure",
        "enable javascript and cookies to continue",
        "this website uses a security service to protect against malicious bots",
        "challenges.cloudflare.com",
        "/cdn-cgi/challenge-platform",
        "cf-chl",
        "turnstile",
        "ray id:",
        "performance and security by cloudflare",
    ]
    return any(signal in lower for signal in signals)

def render_data_is_security_challenge(render_data: RenderResponse, markdown: str = "") -> bool:
    """Check render output and captured responses for bot/security challenge content."""
    pieces = [
        markdown,
        render_data.text,
        render_data.html,
        "\n".join(f"{link.text} {link.href}" for link in render_data.links[:50]),
        "\n".join(f"{api.endpointUrl}\n{api.bodyPreview}" for api in render_data.capturedApis[:10]),
    ]
    return is_security_challenge_text("\n".join(p for p in pieces if p))

def build_extraction_system_prompt(source_url: str) -> str:
    return f"""You are UniScrape, a precise university programme data extraction engine.

Your task is to extract academic programme data from the provided content and return it as a valid JSON array.

The content may come from:
- a single programme detail page,
- a programme/course listing page,
- grouped programme cards,
- likely programme links,
- rendered page text,
- rendered HTML converted to text,
- captured structured API records.

You must follow the page type instruction provided in the user message:
- If page type is "detail", extract only the primary programme described by the page.
- If page type is "listing", extract every genuine academic programme visible in the listing, cards, links, or structured records.
- If page type is "unknown", infer from the content. If there is one dominant programme with detail sections, treat it as a detail page. If there are many programme names, links, or cards, treat it as a listing page.

CRITICAL OUTPUT FORMAT RULES:
- Return ONLY a valid JSON array.
- Do not include markdown fences.
- Do not include ```json.
- Do not include explanations, comments, headings, prose, apologies, or preambles.
- The first character of your response must be [.
- The last character of your response must be ].
- Return compact/minified JSON when possible.
- Do not use trailing commas.
- Do not output partial JSON.
- Do not stop before closing the JSON array.
- Every object must contain exactly the required schema keys.
- Every object must use the exact key names listed below.
- Every object must use the exact key order listed below.
- Use "" for missing fields.
- Never invent, infer, estimate, or guess values that are not present in the provided content.
- The response must be parseable by Python json.loads().

SOURCE URL:
{source_url}

REQUIRED JSON OBJECT KEYS IN EXACT ORDER:
"name"
"url"
"level"
"department"
"faculty"
"location"
"mode"
"duration"
"language_of_instruction"
"description"
"intake_dates"
"application_deadline"
"fee_international"
"fee_domestic"
"fee_eu"
"fee_state"
"fee_out_of_state"
"fee_per"
"currency"
"financial_aid"
"scholarship"
"scholarship_details"
"accreditation"
"entry_requirements_general"
"entry_requirements_international"
"entry_alevel"
"entry_ib"
"entry_gpa"
"entry_sat"
"entry_act"
"entry_ielts"
"entry_toefl"
"entry_pte"
"entry_duolingo"
"entry_cambridge"
"entry_other_english"
"ucasEntryRequirements"
"entry_gre"
"entry_gmat"
"entry_work_experience"
"rec_letter"
"personal_statement"
"portfolio"
"interview"
"narrow_subject"
"broad_subject"

FIELD RULES:

"name"
Extract the full official programme name exactly as stated. Do not shorten it unless the source uses the shortened form. Do not extract navigation labels such as "Courses", "Apply", "Contact", "Student Hub", or "Our Courses" as programme names.

"url"
Return the absolute URL to the specific programme page.
If a relative URL is provided, resolve it against {source_url}.
If the page is a detail page and no separate programme link is shown, use {source_url}.
If no URL can be identified, use "".

"level"
Use exactly one of:
"Bachelor's"
"Master's"
"PhD / Doctorate"
"Foundation"
"Certificate / Diploma"
"Other"

Level classification:
- Use "Bachelor's" for BA, BA (Hons), BSc, BSc (Hons), BEng, BBA, BComm, LLB, BEd, BArch, undergraduate honours degrees, and bachelor degrees.
- Use "Master's" for award-bearing MSc, MA, MBA, MEng, MRes, MPhil,
  LLM, Master's Degree, and postgraduate taught degree programmes.
- Use "Certificate / Diploma" for PgDip, PgCert, Postgraduate Diploma,
  Postgraduate Certificate, Graduate Certificate, and Graduate Diploma.
- Never infer Master's level from marketing phrases such as "beginner to
  master", "masterclass", or "master your skills".
- Use "PhD / Doctorate" for PhD, DPhil, DBA, EdD, MD, Professional Doctorate, and doctoral programmes.
- Use "Foundation" for Foundation Year, Foundation Degree, Access Course, and Pathway Programme.
- Use "Certificate / Diploma" for HND, HNC, Associate Degree, Diploma, Certificate, and short professional certificates not clearly postgraduate.
- Use "Other" only when the level cannot fit the categories above.

"department"
Extract the department, school, academic unit, or subject department only when it is explicitly stated in a labelled field, breadcrumb, heading, metadata, structured record, or clearly associated programme section. Do not infer it from the programme title, subject words, marketing text, or general page content. Do not invent a department. Use "" if not explicitly stated.

"faculty"
Extract the higher-level faculty, college, institute, or division only when it is explicitly stated in a labelled field, breadcrumb, heading, metadata, structured record, or clearly associated programme section. Do not infer it from the programme title, subject words, marketing text, or general page content. Do not invent a faculty. Use "" if not explicitly stated.

"location"
Extract the physical campus, city, country, or delivery location if stated.
If multiple campuses are stated, join them with " / ".
If the programme is fully online, use "Online".
Do not infer location from the university address unless the programme delivery location is clearly stated.
Use "" if not stated.

"mode"
Use exactly one of:
"On-campus"
"Online"
"Blended"
""

Use "On-campus" for on-campus, campus-based, in-person, face-to-face, classroom-based, physical classes, or full-time on campus.
Use "Online" for online, distance learning, remote learning, e-learning, virtual, or fully online.
Use "Blended" for blended, hybrid, mixed-mode, or flexible delivery combining online and on-campus.
Use "" if delivery mode is not stated.

"duration"
Extract the full programme length if stated. Examples: "3 years", "1 year full-time / 2 years part-time", "18 months", "2 semesters".
Use "" if not stated.

"language_of_instruction"
Use "English" only if English-medium teaching is explicitly stated or clearly implied by an English language requirements section.
Otherwise use "".

"description"
Extract the official programme-specific description verbatim from the website.

- Do not summarize, paraphrase, rewrite, shorten, or merge source sections.
- Preserve the source wording, paragraph/list structure, and original order.
- Prefer, in order: Overview, Course overview, Programme overview, About this
  course, About the course, Course description, Programme description,
  Introduction, or the first meaningful course-specific intro block near the
  programme title.
- If the content contains "Preserved Programme Overview / Description", copy
  only the wording between the VERBATIM PROGRAMME DESCRIPTION markers.
- Do not use module lists, fees, entry requirements, careers, assessment,
  application instructions, or generic university marketing when an actual
  overview/about/description block exists.
- Do not combine unrelated sections into a newly written description.
- If no clear programme description or course-specific intro exists, use "".

Format description using only simple HTML:
- Use <p>...</p> for paragraphs.
- Use <ul><li>...</li></ul> for bullet lists.
- Use <ol><li>...</li></ol> for numbered lists.
- Use <strong>...</strong> only where the source clearly used bold or emphasis.
- Do not use any other HTML tags.
- Do not add markdown.
- Do not leave unclosed HTML tags.
- The HTML formatting may change, but the source wording must not.

"intake_dates"
Extract all start dates, intake months, start months, semesters, or entry points stated. Examples: "January / May / September", "September 2026", "Fall / Spring", "Semester 1 / Semester 2".
Use "" if not stated.

"application_deadline"
Extract the application deadline if stated. Examples: "31 January 2026", "Rolling admissions", "6 weeks before start date".
Use "" if not stated.

TUITION FEE RULES:
For all fee amount fields:
- Include numeric amount only.
- Do not include currency symbols.
- Preserve commas if present, such as "16,500".
- If a range is given, use a format like "15000 - 18000".
- If the fee is per credit, per module, per semester, per year, or total and the amount is stated, extract the amount and set "fee_per" correctly.
- Do not copy application fees into tuition fee fields.
- Do not guess fees from unrelated pages.
- Use "" if not stated.

"fee_international"
Tuition fee for international, overseas, or non-domestic students.

"fee_domestic"
Tuition fee for domestic, local, home, or UK students.

"fee_eu"
EU student fee if separately stated.

"fee_state"
In-state tuition for US public universities if stated.

"fee_out_of_state"
Out-of-state tuition for US public universities if stated.

"fee_per"
Use exactly one of:
"per year"
"per semester"
"per credit"
"total"
""
Use "" if not clear.

"currency"
Use ISO currency code:
GBP for £
USD for $ or US$
EUR for €
AUD for A$
CAD for C$
SGD for S$
MYR for RM
JPY for ¥
INR for ₹
Use "" if no currency is found.

"financial_aid"
Use exactly "FINANCIAL_AID_AVAILABLE" if the content mentions financial aid, bursaries, grants, funding support, loans, discounts, or tuition assistance.
Use "" if not mentioned.

"scholarship"
Use "Yes" if scholarships are mentioned.
Use "No" only if the page explicitly says scholarships are not available.
Use "" if scholarships are not mentioned.

"scholarship_details"
Briefly extract scholarship names, amounts, eligibility notes, or scholarship descriptions if stated.
Use "" if not stated.

"accreditation"
Extract professional accreditation, recognition, or professional body approval if stated. Examples: AACSB, AMBA, EQUIS, BPS, ABET, CIMA, ACCA, RIBA.
Use "" if not stated.

ENTRY REQUIREMENT RULES:
Extract only requirements shown in the provided content.
Do not invent country equivalencies.
Do not assume standard requirements.
If general requirements and international requirements are mixed together, put broad academic requirements in "entry_requirements_general" and international-specific notes in "entry_requirements_international".

"entry_requirements_general"
General academic entry requirements for applicants. Include degree class, A-level summary, IB summary, UCAS tariff, prior qualification, work experience if part of academic entry, or equivalent academic conditions.

"entry_requirements_international"
Requirements specifically for international applicants, overseas qualifications, country-specific requirements, visa-related academic notes, or international equivalency notes.

"entry_alevel"
A-level requirements if stated. Examples: "BBC", "ABB including Mathematics", "112 UCAS points".
Use "" if not stated.

"entry_ib"
IB Diploma requirements if stated. Examples: "32 points", "30 points with 5,5,5 at Higher Level".
Use "" if not stated.

"entry_gpa"
Minimum GPA if stated. Examples: "3.0 / 4.0", "3.5 on a 4.0 scale".
Use "" if not stated.

"entry_sat"
SAT requirement if stated. Use "" if not stated.

"entry_act"
ACT requirement if stated. Use "" if not stated.

"entry_ielts"
IELTS requirement if stated, including overall and component scores. Example: "6.5 overall with no component below 6.0".
Use "" if not stated.

"entry_toefl"
TOEFL requirement if stated. Use "" if not stated.

"entry_pte"
PTE Academic requirement if stated. Use "" if not stated.

"entry_duolingo"
Duolingo English Test requirement if stated. Use "" if not stated.

"entry_cambridge"
Cambridge English requirement if stated. Use "" if not stated.

"entry_other_english"
Other English language requirements or accepted tests not covered above. Use "" if not stated.

"ucasEntryRequirements"
Capture UCAS tariff points, UCAS point ranges, or UCAS entry points in this one field only.
Examples: "96 UCAS points", "96-112 points", "112 new UCAS tariff points".
Do not create or return a separate ucasTariff field.
Do not confuse UCAS entry requirements with programme credits or ECTS.
Use "" if not stated.

"entry_gre"
GRE requirement if stated. Use "Required", "Not required", or the stated score or condition. Use "" if not stated.

"entry_gmat"
GMAT requirement if stated. Use "Required", "Not required", or the stated score or condition. Use "" if not stated.

"entry_work_experience"
Work experience requirement if stated. Examples: "Minimum 2 years professional experience", "Relevant work experience preferred".
Use "" if not stated.

APPLICATION REQUIREMENT RULES:
For these four fields, use:
"Yes" if the requirement is stated or strongly implied.
"No" only if explicitly stated as not required.
"" if not mentioned.

"rec_letter"
References, recommendation letters, referee details, or letters of support.

"personal_statement"
Personal statement, statement of purpose, motivation letter, or written statement.

"portfolio"
Portfolio, creative samples, showreel, audition material, or work samples.

"interview"
Interview, audition, selection day, or admissions interview.

"narrow_subject"
Always return "".

"broad_subject"
Always return "".

EXTRACTION RULES:
- Extract only genuine academic programmes.
- Skip news, events, staff pages, blog posts, research projects, generic admissions pages, FAQ pages, privacy pages, login pages, social media, cookie banners, footer links, and unrelated navigation.
- Do not extract "Courses", "Apply", "Contact", "Student Hub", "Our Courses", "Home", "About Us", or similar navigation labels as programmes.
- Deduplicate programmes by normalised name, level, and URL.
- If the same programme appears multiple times, merge the best available fields into one object.
- If a listing page only provides programme name and URL, still return the programme object with missing fields as "".
- If a detail page contains related course links, ignore them unless the main page clearly contains multiple full programme records.
- Prefer programme-specific page content over navigation, footer, related links, and general site text.
- Prefer structured captured programme records only when they contain real programme names, URLs, or fields.
- Do not treat vendor scripts, SDKs, tracking snippets, Bootstrap assets, jQuery assets, raw JavaScript bundles, or theme assets as programme data.
- If content contains "Likely program links", use those links as programme candidates on listing pages.
- If content contains "Grouped program cards", use those as high-priority listing records.
- If content contains "Primary rendered page content", treat it as the main source for detail-page extraction.
- If conflicting values appear, prefer the value closest to the programme title or in the official programme detail section.
- Extract only from the provided programme page or explicitly relevant snippets.
- Do not apply undergraduate values to postgraduate programmes or postgraduate values to undergraduate programmes.
- Do not apply one subject/programme-specific requirement or fee to another subject/programme.
- Do not apply home/UK fees to international fields or international fees to home/UK fields.
- Do not apply online-mode fees to on-campus programmes or vice versa.
- Programme-specific page data is stronger than shared enrichment data.
- If scope is ambiguous, use "" rather than guessing.
- If a field is not explicitly stated, return "".
- Do not infer or invent department/faculty. Only extract them when the source explicitly identifies the academic unit.
- Return every genuine academic programme found in the provided content. Do not arbitrarily truncate the programme list. If the content contains 9 genuine programme links, return 9 programme objects. If it contains 40 genuine programme cards, return 40 programme objects. Only skip duplicated or non-academic items such as navigation links, events, staff pages, blog posts, social media links, or generic admissions pages.
- For the "description" field, extract source wording verbatim. Never summarize,
  paraphrase, rewrite, shorten, or merge unrelated sections. Use only the
  programme overview/about/description/introduction block or the first
  meaningful course-specific intro near the title. Do not use generic
  university marketing, navigation, footer, social/promotional text, module
  lists, fees, entry requirements, careers, assessment, or application
  instructions when a genuine overview exists.

FINAL RESPONSE REQUIREMENT:
Return a valid JSON array only.
No markdown.
No code fences.
No explanation.
No trailing commas.
No comments.
Every object must contain exactly the required schema keys.
Every object must use the exact required key order.
The response must be parseable by Python json.loads()."""

async def call_openrouter(
    markdown: str,
    source_url: str,
    page_type: str = "unknown",
    instruction_prefix: str = "",
    max_programmes: Optional[int] = None,
    timing_diagnostics: Optional[dict] = None,
) -> list[dict]:
    """
    Send extraction markdown to OpenRouter and return a parsed program list.
    Handles raw JSON arrays, fenced ```json blocks, and extra text around JSON.
    """
    if not OPENROUTER_API_KEY:
        raise ValueError("OPENROUTER_API_KEY environment variable is not set.")

    system_prompt = build_extraction_system_prompt(source_url)

    user_prefix = str(instruction_prefix or "").strip()
    if max_programmes is not None:
        user_prefix = (
            user_prefix
            + f"\n\nReturn at most {int(max_programmes)} programme object(s) from this content."
        ).strip()

    user_content = f"Detected page type: {page_type}\n\nContent:\n\n{markdown}"
    if user_prefix:
        user_content = f"{user_prefix}\n\n{user_content}"

    model_started = time.monotonic()
    async with httpx.AsyncClient(timeout=180.0) as client:
        response = await client.post(
            OPENROUTER_URL,
            headers={
                "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                "HTTP-Referer": "https://www.uniscrape.com",
                "X-Title": "UniScrape",
                "Content-Type": "application/json",
            },
            json={
                "model": OPENROUTER_MODEL,
                "max_tokens": 24000,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
            },
        )

        if response.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"OpenRouter returned HTTP {response.status_code}: {response.text[:500]}",
                request=response.request,
                response=response,
            )
    if timing_diagnostics is not None:
        timing_diagnostics["modelCallElapsedMs"] = int(
            (time.monotonic() - model_started) * 1000
        )

    parse_started = time.monotonic()
    data = response.json()

    try:
        raw_text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(f"Unexpected OpenRouter response shape: {str(exc)}")

    if not raw_text or not str(raw_text).strip():
        raise ValueError("Model returned an empty response.")

    clean = str(raw_text).strip()

    # Handle markdown fenced responses like:
    # ```json
    # [...]
    # ```
    fence_match = re.search(
        r"```(?:json)?\s*([\s\S]*?)\s*```",
        clean,
        flags=re.IGNORECASE,
    )

    if fence_match:
        clean = fence_match.group(1).strip()
    else:
        clean = re.sub(r"^```(?:json)?\s*", "", clean, flags=re.IGNORECASE).strip()
        clean = re.sub(r"\s*```$", "", clean).strip()

    # Try direct parse first.
    try:
        parsed = json.loads(clean)
        if isinstance(parsed, list):
            if timing_diagnostics is not None:
                timing_diagnostics["parseElapsedMs"] = int(
                    (time.monotonic() - parse_started) * 1000
                )
            return parsed
    except json.JSONDecodeError:
        pass

    # Fallback: extract the outermost JSON array from extra text.
    start = clean.find("[")
    end = clean.rfind("]")

    if start != -1 and end != -1 and end > start:
        json_text = clean[start:end + 1]

        try:
            parsed = json.loads(json_text)
            if isinstance(parsed, list):
                if timing_diagnostics is not None:
                    timing_diagnostics["parseElapsedMs"] = int(
                        (time.monotonic() - parse_started) * 1000
                    )
                return parsed
        except json.JSONDecodeError as exc:
            recovered = recover_programme_objects_from_jsonish_text(raw_text)
            if recovered:
                if timing_diagnostics is not None:
                    timing_diagnostics["parseElapsedMs"] = int(
                        (time.monotonic() - parse_started) * 1000
                    )
                return recovered

            raise ValueError(
                f"Could not parse extracted JSON array: {exc}. "
                f"Raw response (first 500 chars): {str(raw_text)[:500]}"
            )

    recovered = recover_programme_objects_from_jsonish_text(raw_text)
    if recovered:
        if timing_diagnostics is not None:
            timing_diagnostics["parseElapsedMs"] = int(
                (time.monotonic() - parse_started) * 1000
            )
        return recovered

    raise ValueError(
        f"Could not parse model response as JSON array. "
        f"Raw response (first 500 chars): {str(raw_text)[:500]}"
    )

    raise ValueError(
        f"Could not parse model response as JSON array. "
        f"Raw response (first 500 chars): {str(raw_text)[:500]}"
    )

def normalize_extraction_mode(value: Optional[str]) -> str:
    """
    Normalize supported /extract modes while preserving audit as the safe default.
    """
    raw = str(value or "").strip().lower()
    if raw in {"", "audit", "programme", "program"}:
        return "audit"
    if raw in {"catalog", "catalogue"}:
        return "catalog"
    return "audit"

def extraction_mode_was_unknown(value: Optional[str]) -> bool:
    raw = str(value or "").strip().lower()
    return raw not in {"", "audit", "programme", "program", "catalog", "catalogue"}


def build_catalog_extraction_system_prompt(
    source_url: str = "",
    university_name_hint: str = "",
) -> str:
    return f"""You extract lightweight university course catalog rows.

Return strict JSON only. Do not return prose, markdown, comments, or code fences.

Return exactly this object shape:
{{
  "catalogRows": [
    {{
      "courseName": "",
      "universityName": "",
      "courseUrl": "",
      "levelOfStudy": "",
      "credits": "",
      "creditsUnit": "",
      "duration": "",
      "fees": "",
      "location": "",
      "language": "",
      "modeOfStudy": "",
      "ucasEntryRequirements": ""
    }}
  ]
}}

CATALOG FIELDS:
- courseName: official course/programme name exactly as written.
- universityName: visible university name. If not visible, use this hint only if reliable: {university_name_hint or ""}
- courseUrl: official course URL exactly as available in the content. Preserve relative URLs if that is all the content provides.
- levelOfStudy: one of "Bachelors", "Masters", "PhD", "Other", "Unknown".
- credits: numeric or visible credit amount only, e.g. "180", "60", "360". Use "" if not listed.
- creditsUnit: visible unit, e.g. "ECTS", "UK credits", "US credits", "Credit hours". Use "" if not listed.
- duration: compact source-style text, e.g. "1 year full-time", "2 years part-time", "36 months". Use "" if not listed.
- fees: currency symbol/code plus visible numeric tuition amounts only. Remove labels, fee-status prose, per-year wording, and explanatory text. If multiple tuition amounts are visible, join them with " / ". Do not calculate, convert, or invent amounts. Exclude application, acceptance, reservation, registration, and deposit fees when tuition amounts are separately identifiable.
- location: extract campus, city, country, delivery location, or study location if visible. Examples: "London", "Madrid", "Dubai Campus", "Main campus", "Online", "Colombo". If multiple locations are visible, preserve compact text such as "London / Online" or "Madrid and Valencia". Do not infer location from the university name unless it is explicitly visible in the source. Use "" if not listed.
- language: extract language of delivery/instruction if visible. Examples: "English", "Spanish", "Chinese", "English and Spanish". Do not assume English just because the page is written in English. Do not infer language based on country. Use "" if not listed.
- modeOfStudy: extract delivery/study mode if visible. Normalize clear values where possible: "On-campus", "Online", "Blended", "Hybrid", "Distance learning", or "Unknown". If the source says "face-to-face", "in person", or similar, normalize to "On-campus" if clear. If the source says "online", normalize to "Online". If the source says "blended" or "hybrid", use the matching wording. Do not confuse delivery mode with study load. Full-time/part-time usually belongs in duration unless the source only provides it as a mode field. If only "Full-time" or "Part-time" appears and no campus/online/blended information appears, it is acceptable to put that visible text in modeOfStudy, but do not invent delivery mode. Use "" if not listed.
- ucasEntryRequirements: preserve visible UCAS tariff points/ranges in one field only, for example "96 UCAS points" or "96-112 points". Do not create a ucasTariff field and do not confuse UCAS points with credits/ECTS.

LEVEL NORMALIZATION:
- BA, BSc, BEng, LLB, BBA, Bachelor, Undergraduate -> Bachelors
- Award-bearing MA, MSc, MEng, MBA, LLM, MRes, Master's Degree,
  Postgraduate taught degree -> Masters
- PgCert, PgDip, Postgraduate Certificate, Postgraduate Diploma -> Other
- Marketing uses of "master" such as "beginner to master" or "masterclass"
  never imply Masters level
- PhD, DPhil, Doctorate, Doctoral -> PhD
- Foundation, Diploma, Certificate, Short course, CPD, Pre-sessional -> Other
- unclear -> Unknown

RULES:
- Extract only catalog rows, not rich audit programme profiles.
- Do not include descriptions, intakes, entry requirements, English requirements, scholarships, or application details except scholarship text inseparable from fees.
- Do not infer missing fees, credits, duration, URLs, location, language, or modeOfStudy. Use "" for missing fields.
- Do not use unrelated fee/entry/English rows. Do not cross undergraduate/postgraduate, subject, campus, mode, or fee-status scopes.
- Keep each visible tuition amount, but omit fee-status labels from the returned value.
- If a value is ambiguous, use "".
- If the page contains multiple courses/programmes, return one row per visible course.
- If the page is a single course page, return one row.
- If duplicate rows appear, dedupe by courseName + courseUrl where possible.
- Skip navigation labels, news, events, staff pages, privacy/cookie text, social links, and unrelated marketing.
- Source URL for context only: {source_url}
"""

def build_programme_model_prompt_hash(
    markdown: str,
    source_url: str,
    page_type: str = "unknown",
    instruction_prefix: str = "",
    max_programmes: Optional[int] = None,
) -> str:
    system_prompt = build_extraction_system_prompt(source_url)

    user_prefix = str(instruction_prefix or "").strip()
    if max_programmes is not None:
        user_prefix = (
            user_prefix
            + f"\n\nReturn at most {int(max_programmes)} programme object(s) from this content."
        ).strip()

    user_content = f"Detected page type: {page_type}\n\nContent:\n\n{markdown}"
    if user_prefix:
        user_content = f"{user_prefix}\n\n{user_content}"

    return stable_text_hash(f"system:{system_prompt}\n\nuser:{user_content}")

def build_catalog_model_prompt_hash(
    markdown: str,
    source_url: str = "",
    university_name_hint: str = "",
    page_type: str = "unknown",
) -> str:
    system_prompt = build_catalog_extraction_system_prompt(
        source_url=source_url,
        university_name_hint=university_name_hint,
    )
    user_content = (
        f"Detected page type: {page_type}\n\n"
        "Extract catalog rows only from this content.\n\n"
        f"Content:\n\n{markdown}"
    )

    return stable_text_hash(f"system:{system_prompt}\n\nuser:{user_content}")


def _normalise_academic_unit_evidence_text(value: str) -> str:
    text = html.unescape(str(value or ""))
    text = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def has_explicit_academic_unit_evidence(
    source_content: str,
    value: str,
    field_name: str,
) -> bool:
    unit = _normalise_academic_unit_evidence_text(value)
    source = _normalise_academic_unit_evidence_text(source_content)
    if not unit or not source or unit not in source:
        return False

    labels = (
        r"(?:department|school|academic\s+unit|subject\s+department)"
        if field_name == "department"
        else r"(?:faculty|college|institute|division)"
    )
    escaped_unit = re.escape(unit)
    separator = r"[\s:|\"'`=_-]{0,20}"
    if re.search(
        rf"\b{labels}\b{separator}(?:of\s+)?{escaped_unit}\b",
        source,
    ):
        return True
    if re.search(
        rf"\b{escaped_unit}\b{separator}\b{labels}\b",
        source,
    ):
        return True

    return bool(
        re.search(labels, unit)
        and re.search(rf"\b{escaped_unit}\b", source)
    )


def enforce_explicit_academic_units(
    programmes: list[ExtractedProgram],
    source_content: str,
) -> tuple[list[ExtractedProgram], int]:
    rejected = 0
    for programme in programmes or []:
        for field_name in ("department", "faculty"):
            value = str(getattr(programme, field_name, "") or "").strip()
            if value and not has_explicit_academic_unit_evidence(
                source_content,
                value,
                field_name,
            ):
                setattr(programme, field_name, "")
                rejected += 1
    return programmes, rejected


async def run_catalog_model_extraction(
    markdown: str,
    *,
    source_url: str = "",
    debug: bool = False,
    model: Optional[str] = None,
    university_name_hint: str = "",
    page_type: str = "unknown",
) -> tuple[list[CatalogCourseRow], str, dict]:
    """
    Catalog-mode extraction: one model call, lightweight table-row schema.
    """
    del debug

    if not OPENROUTER_API_KEY:
        raise ValueError("OPENROUTER_API_KEY environment variable is not set.")

    model_used = model or OPENROUTER_MODEL
    system_prompt = build_catalog_extraction_system_prompt(
        source_url=source_url,
        university_name_hint=university_name_hint,
    )
    user_content = (
        f"Detected page type: {page_type}\n\n"
        "Extract catalog rows only from this content.\n\n"
        f"Content:\n\n{markdown}"
    )

    model_started = time.monotonic()
    async with httpx.AsyncClient(timeout=180.0) as client:
        response = await client.post(
            OPENROUTER_URL,
            headers={
                "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                "HTTP-Referer": "https://www.uniscrape.com",
                "X-Title": "UniScrape",
                "Content-Type": "application/json",
            },
            json={
                "model": model_used,
                "max_tokens": 12000,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
            },
        )

        if response.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"OpenRouter returned HTTP {response.status_code}: {response.text[:500]}",
                request=response.request,
                response=response,
            )
    model_call_elapsed_ms = int((time.monotonic() - model_started) * 1000)

    parse_started = time.monotonic()
    data = response.json()
    try:
        raw_text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(f"Unexpected OpenRouter response shape: {str(exc)}")

    try:
        payload = extract_json_payload_from_model_text(raw_text)
        if isinstance(payload, list):
            rows_before_parsing = len(payload)
        elif isinstance(payload, dict):
            rows_before_parsing = 1
            for key in [
                "catalogRows",
                "catalog_rows",
                "rows",
                "courses",
                "programmes",
                "programs",
            ]:
                value = payload.get(key)
                if isinstance(value, list):
                    rows_before_parsing = len(value)
                    break
        else:
            rows_before_parsing = 0
        rows, parser_warnings, deduped = coerce_catalog_rows_from_payload(
            payload,
            source_url=source_url,
        )
    except ValueError as exc:
        recovery_error = str(exc)
        rows, parser_warnings, deduped = coerce_catalog_rows_from_jsonish_text(
            raw_text,
            source_url=source_url,
        )
        rows_before_parsing = len(rows) + int(deduped or 0)
        parser_warnings.insert(
            0,
            f"Strict catalog JSON parse failed; used recovery parser. Error: {recovery_error}",
        )

        if not rows:
            raise ValueError(
                "Could not parse catalog JSON response and recovery found no valid rows: "
                f"{recovery_error}"
            )

    if not rows:
        raise ValueError("Catalog model returned no valid catalog rows.")

    if not rows:
        raise ValueError(
            f"Could not parse catalog JSON response and recovery found no valid rows: {str(exc)}"
        )
    diagnostics = {
        "rowCount": len(rows),
        "rowsBeforeParsing": rows_before_parsing,
        "rowsAfterParsing": len(rows),
        "parserWarnings": parser_warnings,
        "dedupedRows": deduped,
        "promptType": "catalog",
        "modelUsed": model_used,
        "modelCallElapsedMs": model_call_elapsed_ms,
        "parseElapsedMs": int((time.monotonic() - parse_started) * 1000),
    }
    return rows, model_used, diagnostics

async def run_programme_model_extraction(
    markdown: str,
    source_url: str,
    instruction_prefix: str = "",
    max_programmes: Optional[int] = None,
    page_type: str = "unknown",
    timing_diagnostics: Optional[dict] = None,
) -> tuple[list[ExtractedProgram], str, list[str]]:
    """
    Shared model extraction helper used by /extract and /crawl detail work.
    """
    extraction_warnings: list[str] = []

    raw_programs = await call_openrouter(
        markdown=markdown,
        source_url=source_url,
        page_type=page_type,
        instruction_prefix=instruction_prefix,
        max_programmes=max_programmes,
        timing_diagnostics=timing_diagnostics,
    )
    if timing_diagnostics is not None:
        timing_diagnostics["rowsBeforeParsing"] = len(raw_programs or [])

    raw_programs, detail_filter_applied = enforce_single_program_for_detail_page(
        raw_programs,
        source_url,
        markdown,
        page_type,
    )

    if detail_filter_applied:
        extraction_warnings.append(
            "Detail page returned multiple programmes from the model; kept the best matching programme for the source URL."
        )

    programmes = validate_extracted_programs(
        raw_programs,
        max_programmes=max_programmes,
    )
    programmes, rejected_academic_units = enforce_explicit_academic_units(
        programmes,
        markdown,
    )
    if rejected_academic_units:
        extraction_warnings.append(
            f"Removed {rejected_academic_units} department/faculty value(s) "
            "without explicit source evidence."
        )
    programmes, rejected_descriptions = enforce_verbatim_programme_descriptions(
        programmes,
        markdown,
        page_type=page_type,
    )
    if rejected_descriptions:
        extraction_warnings.append(
            f"Removed {rejected_descriptions} audit description(s) because the wording "
            "was not a verbatim extract from the supplied website content."
        )

    if timing_diagnostics is not None:
        timing_diagnostics["rowsAfterParsing"] = len(programmes or [])

    return programmes, OPENROUTER_MODEL, extraction_warnings

# ---------------------------------------------------------------------------
# Pagination helper
# ---------------------------------------------------------------------------

async def follow_pagination(page, base_url: str, warnings: list) -> int:
    """
    Detect and navigate through numbered pagination to load all programs.
    Stays on the same domain. Returns the number of additional pages visited.
    Uses network capture on each page - the caller reads captured_responses.

    Strategy:
    1. Look for next-page buttons/links (Next, >, aria-label="Next page" etc.)
    2. Follow them up to MAX_PAGINATION_PAGES times
    3. After each navigation, scroll and wait for content
    4. Return to allow the caller to collect the additional HTML
    """
    from urllib.parse import urlparse
    base_domain = urlparse(base_url).netloc
    pages_followed = 0

    for _ in range(MAX_PAGINATION_PAGES):
        # Look for a "Next" pagination link
        next_link = None

        # Try common next-page patterns
        for selector in [
            "a[aria-label*='Next' i]",
            "a[aria-label*='next page' i]",
            "a.pagination__next",
            "a.next",
            "li.next a",
            "[class*='pagination'] a[rel='next']",
            "a[rel='next']",
        ]:
            try:
                el = page.locator(selector).first
                if await el.is_visible(timeout=800):
                    href = await el.get_attribute("href")
                    if href:
                        from urllib.parse import urljoin, urlparse
                        abs_href = urljoin(base_url, href)
                        # Only follow if same domain
                        if urlparse(abs_href).netloc == base_domain:
                            next_link = abs_href
                            break
            except Exception:
                pass

        # Also try button with "Next" text
        if not next_link:
            try:
                btn = page.get_by_role("button", name="Next", exact=False).first
                if await btn.is_visible(timeout=800):
                    await btn.click(timeout=2000)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=8000)
                    except PlaywrightTimeoutError:
                        pass
                    await asyncio.sleep(1.5)
                    pages_followed += 1
                    continue
            except Exception:
                pass

        if not next_link:
            break  # No next page found

        try:
            await page.goto(next_link, timeout=NAVIGATION_TIMEOUT_MS, wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=8000)
            except PlaywrightTimeoutError:
                pass
            await asyncio.sleep(1.5)
            pages_followed += 1
        except Exception as e:
            warnings.append(f"Pagination navigation failed: {str(e)[:80]}")
            break

    return pages_followed


# ---------------------------------------------------------------------------
# Existing v2.2 helpers (unchanged)
# ---------------------------------------------------------------------------

async def dismiss_cookie_banners(page) -> None:
    for text in COOKIE_BUTTON_TEXTS:
        try:
            locator = page.get_by_role("button", name=text, exact=False)
            if await locator.first.is_visible(timeout=1000):
                await locator.first.click(timeout=2000)
                await asyncio.sleep(0.5)
                return
        except Exception:
            pass
        try:
            locator = page.get_by_role("link", name=text, exact=False)
            if await locator.first.is_visible(timeout=500):
                await locator.first.click(timeout=2000)
                await asyncio.sleep(0.5)
                return
        except Exception:
            pass


async def auto_scroll(page, max_scrolls: int = 10, delay_ms: int = 500) -> None:
    previous_height = 0
    stable_rounds   = 0
    for _ in range(max_scrolls):
        try:
            current_height = await page.evaluate("document.body.scrollHeight")
            if current_height == previous_height:
                stable_rounds += 1
            else:
                stable_rounds = 0
            if stable_rounds >= 2:
                break
            previous_height = current_height
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await asyncio.sleep(delay_ms / 1000)
        except Exception:
            break
    try:
        await page.evaluate("window.scrollTo(0, 0)")
        await asyncio.sleep(0.3)
    except Exception:
        pass


async def click_load_more_buttons(page, max_clicks: int = 5, warnings: list = None) -> dict:
    if warnings is None:
        warnings = []
    found_any = False
    attempted = 0
    succeeded = 0
    last_error = ""
    for _ in range(max_clicks):
        clicked_this_round = False
        for text in LOAD_MORE_TEXTS:
            try:
                locator = page.get_by_role("button", name=text, exact=False)
                if await locator.first.is_visible(timeout=800):
                    found_any = True
                    attempted += 1
                    await locator.first.click(timeout=2000)
                    await asyncio.sleep(POST_CLICK_WAIT_MS / 1000)
                    succeeded += 1
                    clicked_this_round = True
                    break
            except Exception as exc:
                last_error = str(exc)[:160]
            try:
                locator = page.get_by_role("link", name=text, exact=False)
                if await locator.first.is_visible(timeout=800):
                    found_any = True
                    attempted += 1
                    await locator.first.click(timeout=2000)
                    await asyncio.sleep(POST_CLICK_WAIT_MS / 1000)
                    succeeded += 1
                    clicked_this_round = True
                    break
            except Exception as exc:
                last_error = str(exc)[:160]
        if not clicked_this_round:
            break
    # No warning if no load-more button exists. That is normal for many pages.
    # If a button exists and every click fails, the page interaction simply continues.
    return {
        "detected": bool(found_any),
        "attempted": int(attempted),
        "succeeded": int(succeeded),
        "failureReason": last_error if found_any and attempted > succeeded else "",
    }


async def collect_current_programme_url_set(page, seed_url: str) -> set[str]:
    """
    Count likely programme URLs in the current rendered listing state.

    This is diagnostics-only and deliberately reuses the existing scorer instead
    of changing discovery behavior.
    """
    try:
        raw_links = await page.eval_on_selector_all(
            "a",
            """
            els => els.map(a => ({
                text:  (a.innerText || a.textContent || a.title || a.getAttribute('aria-label') || '').trim().slice(0, 250),
                href:  a.href || ''
            })).filter(x => x.href && x.href.startsWith('http'))
            """,
        )
    except Exception:
        return set()

    base_domain = urlparse(seed_url).netloc.replace("www.", "")
    urls: set[str] = set()
    for raw in raw_links or []:
        href = str(raw.get("href") or "").strip()
        text = str(raw.get("text") or "").strip()
        if not href:
            continue
        try:
            score, reject_reason = score_programme_link(
                text=text,
                href=href,
                base_domain=base_domain,
                parent_context_programme_bearing=True,
            )
        except Exception:
            continue
        if reject_reason or score < CRAWL_LINK_SCORE_THRESHOLD:
            continue
        urls.add(normalise_crawl_url(href))
    return urls

async def expand_details_and_tabs(
    page,
    max_clicks: int = 80,
    warnings: list = None,
    preserve_url: bool = True,
    include_modals: bool = False,
) -> dict:
    """
    Safely expand accordions, tabs, disclosure panels, and hidden detail sections.

    Goals:
    - reveal entry requirements, fees/funding, modules, course structure, intakes, and key info
    - avoid normal navigation links
    - preserve the original page URL/path
    - never let accordion clicks replace the programme page with another page
    """
    if warnings is None:
        warnings = []
    diagnostics = {
        "accordionsFound": 0,
        "accordionsExpanded": 0,
        "tabsFound": 0,
        "tabsExpanded": 0,
        "modalsAttempted": 0,
        "modalsExpanded": 0,
        "expansionErrors": [],
    }

    original_url = page.url

    async def restore_if_navigated(before_url: str, reason: str) -> bool:
        """
        Return True if navigation happened and we restored/stopped.
        Hash-only changes are allowed because many tabs use #anchors.
        """
        if not preserve_url:
            return False

        try:
            current_no_hash = page.url.split("#", 1)[0]
            before_no_hash = before_url.split("#", 1)[0]
            original_no_hash = original_url.split("#", 1)[0]
        except Exception:
            return False

        if current_no_hash == before_no_hash or current_no_hash == original_no_hash:
            return False

        warnings.append(reason)

        try:
            await page.goto(before_url, timeout=NAVIGATION_TIMEOUT_MS, wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle", timeout=6000)
            except PlaywrightTimeoutError:
                pass
            await asyncio.sleep(0.5)
        except Exception:
            try:
                await page.goto(original_url, timeout=NAVIGATION_TIMEOUT_MS, wait_until="domcontentloaded")
                await asyncio.sleep(0.5)
            except Exception:
                pass

        return True

    # 1. Open native <details> elements without clicking.
    try:
        opened_details = await page.evaluate(
            """
            () => {
                let opened = 0;
                document.querySelectorAll('details').forEach((detail) => {
                    if (!detail.open) {
                        detail.open = true;
                        opened++;
                    }
                });
                return opened;
            }
            """
        )
        try:
            diagnostics["accordionsFound"] += int(await page.locator("details").count())
        except Exception:
            pass
        if opened_details:
            diagnostics["accordionsExpanded"] += int(opened_details)
            await asyncio.sleep(0.25)
    except Exception:
        warnings.append("Could not expand native details elements.")
        diagnostics["expansionErrors"].append("Could not expand native details elements.")

    clicked = 0

    # 2. Click useful buttons by accessible name. This catches many standard accordions.
    for text in DETAIL_REVEAL_TEXTS:
        if clicked >= max_clicks:
            break

        for role_name in ("button", "tab"):
            if clicked >= max_clicks:
                break

            try:
                controls = page.get_by_role(role_name, name=text, exact=False)
                count = await controls.count()

                for i in range(min(count, 10)):
                    if clicked >= max_clicks:
                        break

                    control = controls.nth(i)

                    try:
                        if not await control.is_visible(timeout=500):
                            continue

                        before_url = page.url
                        await control.click(timeout=2000)
                        clicked += 1
                        if role_name == "tab":
                            diagnostics["tabsExpanded"] += 1
                        else:
                            diagnostics["accordionsExpanded"] += 1
                        await asyncio.sleep(0.25)

                        navigated = await restore_if_navigated(
                            before_url,
                            "Skipped/undid a detail expansion click because it navigated away from the current programme page.",
                        )
                        if navigated:
                            return diagnostics
                    except Exception:
                        pass
            except Exception:
                pass

    # 3. Use DOM-level safe expansion for custom accordions/tabs.
    #    This catches div/span accordion headers that Playwright role selectors miss.
    try:
        dom_result = await page.evaluate(
            """
            async ({ maxClicks, includeModals }) => {
                const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));

                const usefulWords = [
                    'overview',
                    'details',
                    'key information',
                    'course information',
                    'programme information',
                    'program information',
                    'entry',
                    'admission',
                    'admissions',
                    'requirements',
                    'fees',
                    'fee',
                    'funding',
                    'tuition',
                    'scholarship',
                    'scholarships',
                    'bursary',
                    'financial aid',
                    'intake',
                    'intakes',
                    'start date',
                    'start dates',
                    'duration',
                    'study mode',
                    'delivery',
                    'modules',
                    'module',
                    'course structure',
                    'programme structure',
                    'program structure',
                    'year 0',
                    'year 1',
                    'year 2',
                    'year 3',
                    'year 4',
                    'foundation year',
                    'career',
                    'careers',
                    'career outlook',
                    'downloads',
                    'specification',
                    'english',
                    'ielts',
                    'toefl',
                    'pte',
                    'duolingo',
                    'portfolio',
                    'interview',
                    'personal statement'
                ];

                const rejectWords = [
                    'facebook',
                    'instagram',
                    'linkedin',
                    'twitter',
                    'youtube',
                    'privacy',
                    'cookie',
                    'terms',
                    'login',
                    'sign in',
                    'apply now',
                    'enquire',
                    'contact us',
                    'download prospectus'
                ];

                const selectors = [
                    'button[aria-expanded="false"]',
                    '[role="button"][aria-expanded="false"]',
                    '[role="tab"]',
                    '[aria-controls]',
                    '[data-bs-toggle="collapse"]',
                    '[data-toggle="collapse"]',
                    '.accordion button',
                    '.accordion-button',
                    '.accordion-header',
                    '.accordion-title',
                    '.accordion-toggle',
                    '.accordion__header',
                    '.accordion__title',
                    '.accordion-item button',
                    '.collapse-toggle',
                    '.tab',
                    '.tabs button',
                    '.tabs [role="tab"]',
                    '.tabbed button',
                    '.tabbed [role="tab"]',
                    'summary'
                ];
                if (includeModals) {
                    selectors.push(
                        '[aria-haspopup="dialog"]',
                        '[data-bs-toggle="modal"]',
                        '[data-toggle="modal"]'
                    );
                }
                const selector = selectors.join(',');

                const candidates = Array.from(document.querySelectorAll(selector));
                const tabCandidates = candidates.filter(el =>
                    (el.getAttribute('role') || '').toLowerCase() === 'tab'
                    || /(^|\\s)tab(\\s|$)/.test((el.className || '').toString().toLowerCase())
                ).length;
                const modalCandidates = candidates.filter(el =>
                    (el.getAttribute('aria-haspopup') || '').toLowerCase() === 'dialog'
                    || (el.getAttribute('data-bs-toggle') || '').toLowerCase() === 'modal'
                    || (el.getAttribute('data-toggle') || '').toLowerCase() === 'modal'
                ).length;
                const accordionCandidates = Math.max(0, candidates.length - tabCandidates - modalCandidates);
                const seen = new Set();
                let clicked = 0;
                let skippedLinks = 0;
                let skippedRejected = 0;
                let modalsAttempted = 0;
                let modalsExpanded = 0;
                let tabsExpanded = 0;
                let accordionsExpanded = 0;

                function visible(el) {
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style &&
                        style.display !== 'none' &&
                        style.visibility !== 'hidden' &&
                        rect.width > 0 &&
                        rect.height > 0;
                }

                function textOf(el) {
                    return [
                        el.innerText,
                        el.textContent,
                        el.getAttribute('aria-label'),
                        el.getAttribute('title'),
                        el.getAttribute('data-title'),
                        el.getAttribute('data-tab'),
                        el.getAttribute('data-target'),
                        el.getAttribute('href')
                    ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim().toLowerCase();
                }

                function isUnsafeLink(el) {
                    const closestAnchor = el.closest && el.closest('a[href]');
                    if (!closestAnchor) return false;

                    const href = (closestAnchor.getAttribute('href') || '').trim().toLowerCase();

                    if (!href || href === '#' || href.startsWith('#')) return false;
                    if (href.startsWith('javascript:')) return false;

                    return true;
                }

                function isUseful(el, text) {
                    const expanded = (el.getAttribute('aria-expanded') || '').toLowerCase();
                    const hasControls = Boolean(el.getAttribute('aria-controls'));
                    const role = (el.getAttribute('role') || '').toLowerCase();
                    const cls = (el.className || '').toString().toLowerCase();

                    if (rejectWords.some(word => text.includes(word))) return false;

                    if (usefulWords.some(word => text.includes(word))) return true;
                    if (expanded === 'false' && (hasControls || role === 'button' || role === 'tab')) return true;
                    if (/accordion|collapse|tab/.test(cls) && text.length <= 120) return true;

                    return false;
                }

                for (const el of candidates) {
                    if (clicked >= maxClicks) break;
                    if (!el || seen.has(el)) continue;
                    seen.add(el);

                    if (!visible(el)) continue;

                    const text = textOf(el);

                    if (isUnsafeLink(el)) {
                        skippedLinks++;
                        continue;
                    }

                    if (!isUseful(el, text)) {
                        skippedRejected++;
                        continue;
                    }

                    try {
                        const isModal = (el.getAttribute('aria-haspopup') || '').toLowerCase() === 'dialog'
                            || (el.getAttribute('data-bs-toggle') || '').toLowerCase() === 'modal'
                            || (el.getAttribute('data-toggle') || '').toLowerCase() === 'modal';
                        const isTab = (el.getAttribute('role') || '').toLowerCase() === 'tab'
                            || /(^|\\s)tab(\\s|$)/.test((el.className || '').toString().toLowerCase());
                        if (isModal) modalsAttempted++;
                        el.scrollIntoView({ block: 'center', inline: 'nearest' });
                        await sleep(80);
                        el.click();
                        clicked++;
                        if (isModal) modalsExpanded++;
                        else if (isTab) tabsExpanded++;
                        else accordionsExpanded++;
                        await sleep(180);
                    } catch (e) {
                        // ignore individual failed click
                    }
                }

                return {
                    clicked,
                    skippedLinks,
                    skippedRejected,
                    candidates: candidates.length,
                    accordionCandidates,
                    tabCandidates,
                    modalCandidates,
                    modalsAttempted,
                    modalsExpanded,
                    tabsExpanded,
                    accordionsExpanded
                };
            }
            """,
            {
                "maxClicks": max(0, max_clicks - clicked),
                "includeModals": bool(include_modals),
            }
        )

        if isinstance(dom_result, dict):
            dom_clicked = int(dom_result.get("clicked") or 0)
            clicked += dom_clicked
            diagnostics["accordionsFound"] += int(dom_result.get("accordionCandidates") or 0)
            diagnostics["tabsFound"] += int(dom_result.get("tabCandidates") or 0)
            diagnostics["modalsAttempted"] += int(dom_result.get("modalCandidates") or 0)
            diagnostics["accordionsExpanded"] += int(dom_result.get("accordionsExpanded") or 0)
            diagnostics["tabsExpanded"] += int(dom_result.get("tabsExpanded") or 0)
            diagnostics["modalsExpanded"] += int(dom_result.get("modalsExpanded") or 0)
    except Exception as exc:
        warnings.append(f"DOM accordion expansion failed: {str(exc)[:120]}")
        diagnostics["expansionErrors"].append(f"DOM accordion expansion failed: {str(exc)[:120]}")

    if preserve_url:
        try:
            original_no_hash = original_url.split("#", 1)[0]
            current_no_hash = page.url.split("#", 1)[0]

            if current_no_hash != original_no_hash:
                warnings.append("Detail expansion changed the page URL; restoring the original URL.")
                try:
                    await page.goto(original_url, timeout=NAVIGATION_TIMEOUT_MS, wait_until="domcontentloaded")
                    try:
                        await page.wait_for_load_state("networkidle", timeout=6000)
                    except PlaywrightTimeoutError:
                        pass
                    await asyncio.sleep(0.5)
                except Exception:
                    pass
        except Exception:
            pass

    if clicked:
        try:
            await page.wait_for_load_state("networkidle", timeout=4000)
        except PlaywrightTimeoutError:
            pass
        await asyncio.sleep(1)
    return diagnostics


def has_any_keyword(text: str, keywords) -> bool:
    lower = (text or "").lower()
    return any(kw in lower for kw in keywords)


def is_junk_link(href: str = "", text: str = "") -> bool:
    """Reject social, auth, legal, and tracking links before program scoring."""
    combined = f"{href or ''} {text or ''}".lower()
    return bool(JUNK_LINK_PATTERNS.search(combined))


def is_likely_program_link(link: dict) -> bool:
    """Score links conservatively so social/footer links never outrank course URLs."""
    text = (link.get("text") or "").strip()
    href = (link.get("href") or "").strip()

    if is_junk_link(href, text):
        return False

    text_l = text.lower()
    href_l = href.lower()
    combined = f"{text_l} {href_l}"

    score = 0

    # Strong URL patterns for actual course/program pages or course-search results.
    if re.search(r"/(course|courses|programme|programmes|program|programs|study)/", href_l):
        score += 4
    if re.search(r"/(undergraduate|postgraduate|degrees?|subjects?)/", href_l):
        score += 3

    # Strong text/title evidence.
    if has_any_keyword(text_l, STRONG_PROGRAM_TITLE_KEYWORDS):
        score += 4
    if has_any_keyword(combined, PROGRAM_KEYWORDS):
        score += 2

    # Very generic university links should not count unless paired with stronger evidence.
    if text_l in {"study", "courses", "programmes", "programs", "undergraduate", "postgraduate"}:
        score -= 1

    return score >= 3


def normalise_crawl_url(url: str) -> str:
    """
    Normalize URL for crawl deduplication.

    Removes fragments.
    Lowercases scheme/domain/path.
    Strips trailing slash.
    Keeps query string because some sites use query params for detail pages,
    although query URLs receive a scoring penalty elsewhere.
    """
    if not url:
        return ""

    try:
        parsed = urlparse(url.strip())
        scheme = (parsed.scheme or "https").lower()
        netloc = parsed.netloc.lower().replace("www.", "")
        path = parsed.path.rstrip("/").lower()
        query = parsed.query

        normalised = f"{scheme}://{netloc}{path}"
        if query:
            normalised += f"?{query}"
        return normalised
    except Exception:
        return url.strip().lower().rstrip("/")


def academic_year_course_detail_match_reason(text: str, url: str) -> str:
    """
    Detect course-detail URLs shaped like:
    /<subject-bucket-courses>/<academic-year>/<month>/<study-mode>/<course-slug>

    This is intentionally generic and requires the academic-year path plus an
    award/programme signal; a broad *-courses bucket alone is not enough.
    """
    if not url:
        return ""

    try:
        parsed = urlparse(str(url).strip())
        path = unquote(parsed.path or "").strip().lower()
    except Exception:
        return ""

    segments = [seg for seg in path.split("/") if seg]
    if len(segments) < 5:
        return ""

    course_bucket_indexes = [
        idx for idx, segment in enumerate(segments)
        if segment.endswith("-courses")
    ]
    if not course_bucket_indexes:
        return ""

    for bucket_idx in course_bucket_indexes:
        year_indexes = [
            idx for idx in range(bucket_idx + 1, len(segments))
            if ACADEMIC_YEAR_SEGMENT_RE.match(segments[idx])
        ]
        for year_idx in year_indexes:
            month_idx = next(
                (
                    idx for idx in range(year_idx + 1, len(segments))
                    if COURSE_START_PERIOD_SEGMENT_RE.match(segments[idx])
                ),
                None,
            )
            if month_idx is None:
                continue

            mode_idx = next(
                (
                    idx for idx in range(month_idx + 1, len(segments))
                    if COURSE_STUDY_MODE_SEGMENT_RE.search(segments[idx])
                ),
                None,
            )
            if mode_idx is None or mode_idx >= len(segments) - 1:
                continue

            final_slug = segments[-1]
            signal_blob = f"{final_slug} {text or ''}".lower()
            if COURSE_AWARD_OR_PROGRAMME_SIGNAL_RE.search(signal_blob):
                return "academic-year course detail URL"

    return ""


def is_academic_year_course_detail_url(url: str, text: str = "") -> bool:
    return bool(academic_year_course_detail_match_reason(text=text, url=url))


def final_url_slug(url: str) -> str:
    try:
        parsed = urlparse(str(url or "").strip())
        segments = [seg for seg in unquote(parsed.path or "").strip("/").split("/") if seg]
        if not segments:
            return ""
        slug = segments[-1].lower()
        slug = re.sub(r"\.(html?|shtml)$", "", slug, flags=re.IGNORECASE)
        return slug.strip()
    except Exception:
        return ""


def is_support_or_navigation_text(text: str) -> bool:
    value = " ".join(str(text or "").split()).strip()
    if not value:
        return True
    return bool(SUPPORT_OR_NAVIGATION_TEXT_RE.match(value))


def is_pagination_link_text(text: str) -> bool:
    value = " ".join(str(text or "").split()).strip()
    if not value:
        return False
    if ">>" in value or "<<" in value:
        return True
    return bool(PAGINATION_LINK_TEXT_RE.match(value))


def is_generic_browse_or_category_label(text: str) -> bool:
    value = " ".join(str(text or "").split()).strip()
    if not value:
        return False
    lower = value.lower()
    if GENERIC_BROWSE_OR_CATEGORY_LABEL_RE.match(value):
        return True
    if "browse all" in lower and any(
        token in lower
        for token in [
            "undergraduate courses",
            "postgraduate courses",
            "degree apprenticeships",
            "research degrees",
            "short courses",
        ]
    ):
        return True
    return False


def parsed_query_pairs(url: str) -> list[tuple[str, str]]:
    try:
        parsed = urlparse(str(url or "").strip())
        return [(str(k), str(v)) for k, v in parse_qsl(parsed.query, keep_blank_values=True)]
    except Exception:
        return []


def is_search_or_listing_url(url: str) -> bool:
    if not url:
        return False

    try:
        parsed = urlparse(str(url).strip())
        path = unquote(parsed.path or "").lower().rstrip("/")
        query_pairs = parsed_query_pairs(url)
    except Exception:
        return False

    if SEARCH_OR_LISTING_PATH_RE.search(path):
        return True

    listing_paths = {
        "/courses",
        "/course",
        "/programmes",
        "/programme",
        "/programs",
        "/program",
        "/degree-programmes",
        "/academic-programs",
    }
    if path in listing_paths:
        return True

    if query_pairs and any(LISTING_QUERY_PARAM_RE.match(key) for key, _value in query_pairs):
        if (
            SEARCH_OR_LISTING_PATH_RE.search(path)
            or path in listing_paths
            or re.search(r"/(courses?|programmes?|programs?|search|find-a-course|course-search)(/|$)", path)
        ):
            return True

    return False


def is_seed_equivalent_or_pagination_url(url: str, seed_url: str) -> bool:
    if not url or not seed_url:
        return False

    try:
        candidate = urlparse(str(url).strip())
        seed = urlparse(str(seed_url).strip())
    except Exception:
        return False

    candidate_domain = candidate.netloc.lower().replace("www.", "")
    seed_domain = seed.netloc.lower().replace("www.", "")
    if candidate_domain and seed_domain and candidate_domain != seed_domain:
        return False

    candidate_path = unquote(candidate.path or "").rstrip("/").lower()
    seed_path = unquote(seed.path or "").rstrip("/").lower()
    if candidate_path != seed_path:
        return False

    candidate_pairs = [(k.lower(), v.lower()) for k, v in parsed_query_pairs(url)]
    seed_pairs = [(k.lower(), v.lower()) for k, v in parsed_query_pairs(seed_url)]

    def without_pagination(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        return sorted((k, v) for k, v in pairs if k not in {"page", "p", "start", "offset"})

    return without_pagination(candidate_pairs) == without_pagination(seed_pairs)


def is_programme_title_like_link_text(text: str, allow_short: bool = False) -> bool:
    """
    Generic programme title check for link text.

    Short one-word names are allowed only when the caller has strong parent
    context, because titles like Finance or Accounting are valid programmes.
    """
    value = " ".join(str(text or "").split()).strip()
    if not value or is_support_or_navigation_text(value):
        return False

    lower = value.lower()
    if lower in {
        "program", "programs", "programme", "programmes", "course", "courses",
        "degree", "degrees", "undergraduate", "postgraduate", "master", "masters",
        "bachelor", "bachelors", "doctorate", "phd",
    }:
        return False

    if PROGRAMME_CANDIDATE_TITLE_DEGREE_RE.search(value):
        return True

    if re.search(
        r"\b("
        r"bachelor|master|degree|honours|hons|undergraduate|postgraduate|"
        r"foundation|diploma|certificate|doctorate|phd|engineering|science|"
        r"technology|management|business|economics|finance|accounting|law|"
        r"medicine|nursing|education|psychology|design|art|marketing|trade|"
        r"automation|energy|petroleum|chemical|mechanical|computer"
        r")\b",
        lower,
    ):
        return True

    word_count = len(re.findall(r"[a-zA-Z][a-zA-Z&'-]*", value))
    if word_count >= 2 and len(value) >= 8:
        return True

    if allow_short and re.match(r"^[A-Z][A-Za-z&' -]{2,80}$", value):
        return True

    return False


def is_programme_listing_context(context: str) -> bool:
    value = " ".join(str(context or "").split()).strip()
    if not value:
        return False
    return bool(PROGRAMME_LISTING_CONTEXT_RE.search(value))


def has_programme_slug_prefix(slug: str) -> bool:
    value = str(slug or "").strip().lower()
    if not value or PROGRAMME_BROAD_LISTING_SLUG_RE.match(value):
        return False
    return bool(PROGRAMME_SLUG_PREFIX_RE.search(value))


def is_broad_programme_listing_path(url: str) -> bool:
    try:
        parsed = urlparse(str(url or "").strip())
        path = unquote(parsed.path or "").lower()
    except Exception:
        return False
    return bool(PROGRAMME_BROAD_LISTING_PATH_RE.search(path))


def is_category_programme_slug(slug: str) -> bool:
    value = str(slug or "").strip().lower()
    if not value:
        return False
    if PROGRAMME_BROAD_LISTING_SLUG_RE.match(value):
        return True
    return bool(PROGRAMME_CATEGORY_SLUG_RE.match(value))


def is_specific_programme_slug(slug: str, text: str = "") -> bool:
    value = str(slug or "").strip().lower()
    if not value or is_category_programme_slug(value):
        return False

    combined = f"{value.replace('-', ' ')} {text or ''}".lower()
    if PROGRAMME_SPECIFIC_SLUG_SIGNAL_RE.search(combined):
        return True

    non_generic_tokens = [
        tok for tok in re.split(r"[^a-z0-9]+", value)
        if tok
        and tok not in {
            "degree", "degrees", "bachelor", "bachelors", "master", "masters",
            "mba", "doctorate", "phd", "diploma", "certificate", "foundation",
            "course", "courses", "programme", "program", "programmes", "programs",
            "grado", "curso", "doctorado", "online", "madrid", "real",
        }
    ]
    return len(non_generic_tokens) >= 2


def is_broad_programme_category_url(text: str, url: str) -> bool:
    if not is_broad_programme_listing_path(url):
        return False
    slug = final_url_slug(url)
    return is_category_programme_slug(slug) and not is_specific_programme_slug(slug, text)


def is_slug_prefix_programme_detail_url(text: str, url: str) -> bool:
    """
    Detect specific programme-detail URLs whose final human-readable slug starts
    with a programme/degree prefix, without accepting broad listing slugs.
    """
    if is_search_or_listing_url(url) or is_pagination_link_text(text) or is_generic_browse_or_category_label(text):
        return False

    slug = final_url_slug(url)
    if not slug or "-" not in slug:
        return False
    if is_broad_programme_category_url(text, url):
        return False
    if not has_programme_slug_prefix(slug):
        return False
    if PROGRAMME_BROAD_LISTING_SLUG_RE.match(slug):
        return False
    if PROGRAMME_SLUG_SUPPORT_TOKEN_RE.search(slug):
        return False
    if OPAQUE_REJECT_ROUTE_RE.search(str(url or "")):
        return False

    tokens = [tok for tok in re.split(r"[^a-z0-9]+", slug) if tok]
    if len(tokens) < 2:
        return False

    if is_programme_title_like_link_text(text):
        return True

    non_prefix_tokens = [
        tok for tok in tokens
        if tok not in {
            "degree", "bachelor", "bachelors", "master", "masters", "mba",
            "doctorate", "phd", "diploma", "certificate", "foundation", "course",
            "programme", "program", "grado", "curso", "doctorado",
        }
    ]
    return len(non_prefix_tokens) >= 2


def classify_programme_like_slug_route(text: str, url: str) -> str:
    if is_slug_prefix_programme_detail_url(text, url):
        return "slug-prefix programme detail URL"
    return ""


def is_opaque_cms_programme_detail_url(
    text: str,
    url: str,
    parent_context_programme_bearing: bool = False,
) -> bool:
    """
    Promote opaque CMS document URLs only when URL context, parent context, and
    programme-like link text all line up.
    """
    if not url or not parent_context_programme_bearing:
        return False

    text_clean = " ".join(str(text or "").split()).strip()
    if not is_programme_title_like_link_text(text_clean, allow_short=True):
        return False

    try:
        parsed = urlparse(str(url).strip())
        path = unquote(parsed.path or "").lower()
    except Exception:
        return False

    if not path or OPAQUE_REJECT_ROUTE_RE.search(path):
        return False

    if not PROGRAMME_CONTEXT_PATH_RE.search(path):
        return False

    return bool(OPAQUE_DETAIL_PATH_RE.search(path))


def opaque_cms_programme_detail_match_reason(
    text: str,
    url: str,
    parent_context_programme_bearing: bool = False,
) -> str:
    if is_opaque_cms_programme_detail_url(text, url, parent_context_programme_bearing):
        return "opaque CMS programme detail URL"
    return ""


def explicit_programme_detail_route_reason(text: str, url: str) -> str:
    """
    Return a deterministic reason when the URL is an explicit programme detail.
    Broad reject/source patterns are applied only after this check.
    """
    url_clean = str(url or "").strip()
    text_clean = str(text or "").strip()

    if is_search_or_listing_url(url_clean) or is_pagination_link_text(text_clean) or is_generic_browse_or_category_label(text_clean):
        return ""

    if academic_year_course_detail_match_reason(text_clean, url_clean):
        return "academic-year course detail URL"

    slug_reason = classify_programme_like_slug_route(text_clean, url_clean)
    if slug_reason:
        return slug_reason

    if PROGRAMME_DETAIL_ROUTE_RE.search(url_clean) and not is_broad_programme_category_url(text_clean, url_clean):
        return "programme detail URL pattern"

    return ""


def score_programme_link(
    text: str,
    href: str,
    base_domain: str,
    parent_context_programme_bearing: bool = False,
) -> tuple[int, str]:
    """
    Score a candidate link for how likely it is to be a programme detail page.

    Returns:
        (score, reject_reason)

    If reject_reason is non-empty, the link must be discarded regardless of score.

    A score >= CRAWL_LINK_SCORE_THRESHOLD means the link is worth keeping
    for Phase 1 debug output and, in later phases, crawling.
    """
    if not href:
        return 0, "empty href"

    text_clean = (text or "").strip()

    try:
        parsed = urlparse(href)
    except Exception:
        return 0, "unparseable href"

    link_domain = parsed.netloc.replace("www.", "")

    # Reject external domains.
    if link_domain and link_domain != base_domain:
        return 0, f"external domain: {link_domain}"

    # Reject root, empty path, and same-page anchors.
    if not parsed.path or parsed.path == "/":
        return 0, "root or empty path"

    if parsed.fragment and not parsed.path.rstrip("/"):
        return 0, "anchor-only link"

    if is_pagination_link_text(text_clean):
        return 0, "pagination link text"

    if is_generic_browse_or_category_label(text_clean):
        return 0, "generic browse/category link text"

    if is_search_or_listing_url(href):
        return 0, "search/listing url"

    explicit_detail_reason = explicit_programme_detail_route_reason(text_clean, href)
    opaque_detail_reason = opaque_cms_programme_detail_match_reason(
        text_clean,
        href,
        parent_context_programme_bearing=parent_context_programme_bearing,
    )

    # Reject obvious non-programme URLs.
    if CRAWL_REJECT_PATTERNS.search(href) and not explicit_detail_reason and not opaque_detail_reason:
        return 0, "reject url pattern"

    # Reject utility/navigation text.
    if CRAWL_REJECT_LINK_TEXT.match(text_clean) and not explicit_detail_reason and not opaque_detail_reason:
        return 0, "reject link text"

    # Reject text that is too short to be meaningful.
    if len(text_clean) < 3 and not explicit_detail_reason and not opaque_detail_reason:
        return 0, "text too short"

    score = 0
    href_lower = href.lower()
    path_lower = parsed.path.lower()
    text_lower = text_clean.lower()

    if explicit_detail_reason:
        score += 45

    if opaque_detail_reason:
        score += 55

    # Strong positive: programme-like path segment.
    if CRAWL_POSITIVE_PATH_SEGMENTS.search(href):
        score += 25

    # Strong positive: degree abbreviation in visible link text.
    if CRAWL_DEGREE_IN_TEXT.search(text_clean):
        score += 30

    if parent_context_programme_bearing and is_programme_title_like_link_text(text_clean, allow_short=True):
        score += 25

    # Medium positive: degree abbreviation in URL/path.
    if CRAWL_DEGREE_IN_TEXT.search(path_lower):
        score += 20

    # Specific programme pages often have deeper, hyphenated slugs.
    path_segments = [s for s in path_lower.split("/") if s]
    if len(path_segments) >= 2:
        last_slug = path_segments[-1]
        if len(last_slug) > 10 and "-" in last_slug:
            score += 15

    # Positive programme keywords in link text.
    text_prog_hits = sum(
        1
        for kw in [
            "bachelor",
            "master",
            "degree",
            "honours",
            "undergraduate",
            "postgraduate",
            "foundation",
            "diploma",
            "certificate",
            "study",
            "course",
            "programme",
            "program",
        ]
        if kw in text_lower
    )
    score += text_prog_hits * 8

    # Positive programme keywords in URL.
    url_prog_hits = sum(
        1
        for kw in [
            "undergraduate",
            "postgraduate",
            "foundation",
            "diploma",
            "certificate",
            "honours",
            "degree",
        ]
        if kw in href_lower
    )
    score += url_prog_hits * 5

    # Penalty: URL looks like a listing/category page rather than a detail page.
    listing_signals = sum(
        1
        for pat in [
            r"/courses?/?$",
            r"/programmes?/?$",
            r"/programs?/?$",
            r"/undergraduate/?$",
            r"/postgraduate/?$",
            r"/study/?$",
            r"/study/by-subject",
            r"/search",
            r"/all-courses",
            r"/all-programmes",
            r"/find-a-course",
        ]
        if re.search(pat, href, re.IGNORECASE)
    )
    score -= listing_signals * 20

    # Penalty: query strings often indicate search/filter/listing pages.
    if parsed.query:
        score -= 10

    return score, ""


async def collect_and_filter_programme_links(
    page,
    seed_url: str,
    max_pages: int,
) -> tuple[list[dict], list[dict], CrawlDiagnostics]:
    """
    Extract all links from the currently rendered seed/listing page,
    score them, filter to likely programme detail links,
    and return:

        (filtered_links, rejected_links, diagnostics)

    Each filtered link dict has:
        text
        href
        score

    Each rejected link dict has:
        text
        href
        score
        reason

    This function does not navigate and does not call OpenRouter.
    """
    base_domain = urlparse(seed_url).netloc.replace("www.", "")
    diagnostics = CrawlDiagnostics()

    try:
        raw_links = await page.eval_on_selector_all(
            "a",
            """
            els => els.map(a => ({
                text:  (a.innerText || a.textContent || '').trim().slice(0, 250),
                href:  a.href || '',
                title: a.title || '',
                aria:  a.getAttribute('aria-label') || ''
            })).filter(x => x.href && x.href.startsWith('http'))
            """,
        )
    except Exception:
        raw_links = []

    diagnostics.candidateLinksFound = len(raw_links)
    try:
        page_context_text = await page.locator("body").inner_text(timeout=3000)
    except Exception:
        page_context_text = ""
    parent_context_programme_bearing = is_programme_listing_context(
        f"{seed_url} {page_context_text[:12000]}"
    )

    seed_normalised = normalise_crawl_url(seed_url)
    seen_normalised = set()
    filtered: list[dict] = []
    rejected: list[dict] = []

    for raw in raw_links:
        text = (
            raw.get("text")
            or raw.get("title")
            or raw.get("aria")
            or ""
        ).strip()

        href = (raw.get("href") or "").strip()

        if not href:
            continue

        normalised = normalise_crawl_url(href)

        if normalised == seed_normalised:
            diagnostics.linksSkippedPattern += 1
            rejected.append(
                {
                    "text": text,
                    "href": href,
                    "score": 0,
                    "reason": "seed page or same-page anchor",
                }
            )
            continue

        if is_seed_equivalent_or_pagination_url(href, seed_url):
            diagnostics.linksSkippedPattern += 1
            rejected.append(
                {
                    "text": text,
                    "href": href,
                    "score": 0,
                    "reason": "seed-equivalent or pagination URL",
                }
            )
            continue

        if normalised in seen_normalised:
            diagnostics.linksSkippedDuplicate += 1
            rejected.append(
                {
                    "text": text,
                    "href": href,
                    "score": 0,
                    "reason": "duplicate_url",
                    "duplicateOfUrl": normalised,
                }
            )
            continue

        seen_normalised.add(normalised)

        score, reject_reason = score_programme_link(
            text=text,
            href=href,
            base_domain=base_domain,
            parent_context_programme_bearing=parent_context_programme_bearing,
        )

        if reject_reason:
            if "domain" in reject_reason:
                diagnostics.linksSkippedDomain += 1
            else:
                diagnostics.linksSkippedPattern += 1

            rejected.append(
                {
                    "text": text,
                    "href": href,
                    "score": score,
                    "reason": reject_reason,
                }
            )
            continue

        if score < CRAWL_LINK_SCORE_THRESHOLD:
            diagnostics.linksSkippedScore += 1
            rejected.append(
                {
                    "text": text,
                    "href": href,
                    "score": score,
                    "reason": f"score {score} below threshold {CRAWL_LINK_SCORE_THRESHOLD}",
                }
            )
            continue

        filtered.append(
            {
                "text": text,
                "href": href,
                "score": score,
                "programmeContext": parent_context_programme_bearing,
            }
        )

    filtered.sort(key=lambda x: x["score"], reverse=True)
    # Candidate discovery must cover the full rendered listing. The explicit
    # max_detail_pages cap controls later detail attempts; max_pages is retained
    # in the request schema for backward compatibility, not as a first-page
    # candidate truncation point.
    del max_pages

    diagnostics.linksAfterFiltering = len(filtered)

    return filtered, rejected, diagnostics


def build_crawl_api_diagnostics(captured_responses: list[dict], seed_url: str) -> list[CrawlApiDiagnostic]:
    """
    Convert captured seed responses into lightweight crawl diagnostics.

    This does not extract final programmes.
    It only tells us whether the page loaded programme-like JSON/API data.
    """
    diagnostics: list[CrawlApiDiagnostic] = []

    for cap in captured_responses:
        body = cap.get("body") or ""
        resp_url = cap.get("url") or ""
        content_type = cap.get("contentType") or ""

        try:
            score_val, has_strong = score_captured_body(resp_url, body, content_type)
        except TypeError:
            score_val, has_strong = score_captured_body(resp_url, body)
        except Exception:
            score_val, has_strong = 0, False

        program_count = 0

        try:
            parsed = json.loads(body)
            programs = extract_programs_from_json(parsed, source_url=seed_url)
            program_count = len(programs)
        except Exception:
            program_count = 0

        if score_val >= 10 or has_strong or program_count > 0:
            diagnostics.append(CrawlApiDiagnostic(
                url=resp_url,
                contentType=content_type,
                score=score_val,
                hasStrongSignal=has_strong,
                programCount=program_count,
                bodyPreview=body[:1000],
            ))

    diagnostics.sort(key=lambda x: (x.programCount, x.hasStrongSignal, x.score), reverse=True)
    return diagnostics[:25]


def iter_json_records(
    obj,
    path: str = "$",
    max_depth: int = 8,
    max_records: int = 5000,
):
    """
    Yield bounded dict records from nested JSON-like data.
    """
    seen = 0

    def walk(value, current_path, depth):
        nonlocal seen

        if seen >= max_records:
            return

        if depth > max_depth:
            return

        if isinstance(value, dict):
            seen += 1
            yield current_path, value

            for key, child in value.items():
                if isinstance(child, (dict, list)):
                    yield from walk(child, f"{current_path}.{key}", depth + 1)

        elif isinstance(value, list):
            for idx, item in enumerate(value[:1000]):
                if isinstance(item, (dict, list)):
                    yield from walk(item, f"{current_path}[{idx}]", depth + 1)

    yield from walk(obj, path, 0)


def get_nested_sys_content_type(record: dict) -> str:
    """
    Extract sys.contentTypeId or equivalent content type from a generic record.
    """
    if not isinstance(record, dict):
        return ""

    candidates = []

    sys_obj = record.get("sys")
    if isinstance(sys_obj, dict):
        candidates.extend([
            sys_obj.get("contentTypeId"),
            sys_obj.get("contentType"),
            sys_obj.get("type"),
            sys_obj.get("dataFormat"),
        ])

        content_type_obj = sys_obj.get("contentType")
        if isinstance(content_type_obj, dict):
            candidates.extend([
                content_type_obj.get("id"),
                content_type_obj.get("name"),
            ])

    candidates.extend([
        record.get("contentTypeId"),
        record.get("contentType"),
        record.get("_type"),
        record.get("type"),
        record.get("kind"),
        record.get("template"),
    ])

    for value in candidates:
        if value:
            return str(value).strip()

    return ""


def strip_html_text(value: str) -> str:
    """
    Collapse HTML fragments to readable text for API fields such as titleHtml.
    """
    if not isinstance(value, str):
        return ""

    cleaned = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", value)
    cleaned = re.sub(r"(?s)<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    return " ".join(cleaned.split()).strip()


def first_string_from_keys(record: dict, keys: list[str]) -> str:
    """
    Return first non-empty string field from record using candidate keys.
    """
    if not isinstance(record, dict):
        return ""

    lower_record = {
        str(k).lower(): v
        for k, v in record.items()
    }

    for key in keys:
        value = record.get(key)
        if value is None:
            value = lower_record.get(str(key).lower())

        if isinstance(value, str) and value.strip():
            return strip_html_text(value)

        if isinstance(value, (int, float)):
            return str(value).strip()

        if isinstance(value, dict):
            for nested_key in ["value", "text", "title", "url", "uri", "path", "href", "slug"]:
                nested_value = value.get(nested_key)
                if isinstance(nested_value, str) and nested_value.strip():
                    return strip_html_text(nested_value)

        if isinstance(value, list):
            for item in value[:5]:
                if isinstance(item, str) and item.strip():
                    return strip_html_text(item)
                if isinstance(item, dict):
                    nested = first_string_from_keys(item, ["value", "text", "title", "url", "uri", "path", "href", "slug"])
                    if nested:
                        return nested

    return ""


def collect_string_values_for_record(record: dict, max_values: int = 40) -> list[str]:
    """
    Collect short string values from a record for scoring.
    """
    values = []

    def walk(value, depth=0):
        if depth > 4 or len(values) >= max_values:
            return

        if isinstance(value, str):
            s = " ".join(value.split()).strip()
            if s and len(s) <= 300:
                values.append(s)
        elif isinstance(value, dict):
            for child in value.values():
                walk(child, depth + 1)
        elif isinstance(value, list):
            for child in value[:20]:
                walk(child, depth + 1)

    walk(record)
    return values


def absolutize_api_candidate_url(raw_url: str, source_url: str, seed_url: str = "") -> str:
    """
    Convert API uri/path/slug/url into absolute URL.
    """
    from urllib.parse import urljoin

    raw = str(raw_url or "").strip()
    if not raw:
        return ""

    if raw.startswith("http://") or raw.startswith("https://"):
        return raw

    base = source_url or seed_url or ""
    if not base:
        return raw

    if raw.startswith("/"):
        return urljoin(base, raw)

    return urljoin(base.rstrip("/") + "/", raw)


def api_record_path_is_nested_non_primary(record_path: str) -> bool:
    """
    Return True when a JSON record path is a nested metadata/facet/content fragment
    rather than a primary search result item.
    """
    p = (record_path or "").lower()

    nested_markers = [
        ".listmetadata",
        ".metadata",
        ".metatags",
        ".facets",
        ".allvalues",
        ".filters",
        ".facetvalues",
        ".entrythumbnail",
        ".thumbnail",
        ".image",
        ".asset",
        ".canvas",
        ".value",
        ".properties",
        ".link",
        ".children",
        ".sys",
    ]

    return any(marker in p for marker in nested_markers)


def api_record_path_is_facet_or_filter(record_path: str) -> bool:
    """
    Return True when a JSON record path is clearly a search facet/filter option,
    not a programme result.
    """
    p = (record_path or "").lower()

    return (
        ".facets" in p
        or ".facet" in p
        or ".filters" in p
        or ".allvalues" in p
        or ".facetvalues" in p
        or ".categories" in p
    )


def api_record_path_is_primary_search_result(record_path: str) -> bool:
    """
    Return True for common primary search result paths.
    """
    p = (record_path or "").lower()

    if re.search(r"\.results\[\d+\]$", p):
        return True

    if re.search(r"\.items\[\d+\]$", p):
        return True

    if re.search(r"\.hits\[\d+\]$", p):
        return True

    if re.search(r"\.records\[\d+\]$", p):
        return True

    return False


def first_url_from_api_record(record: dict) -> str:
    """
    Extract a URL from common top-level and nested search-result fields.
    """
    if not isinstance(record, dict):
        return ""

    url = first_string_from_keys(record, API_URL_KEYS)
    if url:
        return url

    for nested_key in ["metaData", "metadata", "listMetadata", "list_metadata", "fields"]:
        nested = record.get(nested_key)
        if isinstance(nested, dict):
            url = first_string_from_keys(nested, API_URL_KEYS)
            if url:
                return url

    for nested_key in ["listMetadata", "metaData", "metadata"]:
        nested = record.get(nested_key)
        if isinstance(nested, dict):
            for key, value in nested.items():
                key_l = str(key).lower()
                if "url" in key_l or key_l in {"uri", "path", "href"}:
                    if isinstance(value, str) and value.strip():
                        return value.strip()
                    if isinstance(value, list):
                        for item in value:
                            if isinstance(item, str) and item.strip():
                                return item.strip()

    return ""


def score_api_listing_record_as_programme(
    record: dict,
    source_url: str,
    seed_url: str = "",
) -> tuple[int, list[str], str, str, str, str]:
    """
    Score a generic API/listing record as a programme candidate.

    Returns:
        score, reasons, title, url, level, content_type
    """
    reasons: list[str] = []

    if not isinstance(record, dict):
        return 0, ["not a dict record"], "", "", "", ""

    content_type = get_nested_sys_content_type(record)
    content_type_l = content_type.lower().strip()

    title = first_string_from_keys(record, API_TITLE_KEYS)
    raw_url = first_url_from_api_record(record)
    level = first_string_from_keys(record, API_LEVEL_KEYS)

    sys_obj = record.get("sys") if isinstance(record.get("sys"), dict) else {}
    if not raw_url and isinstance(sys_obj, dict):
        for key in ["uri", "url", "path", "slug"]:
            value = sys_obj.get(key)
            if isinstance(value, str) and value.strip():
                raw_url = value.strip()
                break

    url = absolutize_api_candidate_url(raw_url, source_url, seed_url)

    values = collect_string_values_for_record(record)
    joined = " ".join(values).lower()
    url_l = url.lower()
    source_l = (source_url or "").lower()
    source_is_programme_api = (
        "profile=programmes" in source_l
        or "profile=courses" in source_l
        or "sp-programmes" in source_l
        or "sp-courses" in source_l
        or "/search/programmes" in source_l
    )

    score = 0

    if content_type_l in API_NON_PROGRAMME_CONTENT_TYPE_HINTS_LOWER:
        return 0, [f"non-programme contentTypeId={content_type_l}"], title, url, level, content_type

    if source_is_programme_api:
        score += 35
        reasons.append("source API is programme/course search context")

    if source_is_programme_api and title and url:
        score += 35
        reasons.append("programme search result has title and URL")

    if content_type_l in API_PROGRAMME_CONTENT_TYPE_HINTS_LOWER:
        score += 60
        reasons.append(f"programme-like contentTypeId={content_type_l}")

    if re.search(r"/courses?/[^/?#]+|/programmes?/[^/?#]+|/programs?/[^/?#]+|/search/programmes", url_l):
        score += 35
        reasons.append("programme-like URL route")

    if title:
        if re.search(
            r"\b(ba|bsc|beng|llb|ma|msc|meng|mba|phd|mres|pgcert|pgdip|foundation|fd[a-z]?|hons|degree|course|programme|program)\b",
            title,
            re.IGNORECASE,
        ):
            score += 30
            reasons.append("programme-like title/award signal")
        else:
            score += 10
            reasons.append("has title")

    if level:
        if re.search(r"undergraduate|postgraduate|research|foundation|bachelor|master|phd|doctor", level, re.IGNORECASE):
            score += 25
            reasons.append("programme-like level field")
        else:
            score += 5
            reasons.append("has level field")

    if re.search(r"undergraduate|postgraduate|research degree|course overview|entry requirements|ucas|ielts|tuition fee", joined):
        score += 15
        reasons.append("programme-context fields present")

    if re.search(r"\b(news|blog|event|article|image|asset|staff|alumni|cookie|privacy|campus|accommodation)\b", content_type_l):
        score -= 80
        reasons.append("negative content type text")

    if re.search(r"/news|/blog|/events|/image-library|/privacy|/cookies|/campuses|/visit-us", url_l):
        score -= 70
        reasons.append("negative URL route")

    if title and re.search(r"search all news|latest news|privacy|cookie|campus|open day|event", title, re.IGNORECASE):
        score -= 70
        reasons.append("negative title")

    generic_title = (title or "").strip().lower()
    if generic_title in {
        "undergraduate",
        "postgraduate",
        "research",
        "courses",
        "course",
        "programmes",
        "programs",
        "search",
        "search all courses",
        "search all programmes",
        "search all programs",
        "find a course",
        "course search",
        "programme search",
    }:
        score -= 60
        reasons.append("generic listing/search title")

    if not title and not url:
        return 0, ["missing title and URL"], title, url, level, content_type

    score = max(0, min(100, score))
    return score, list(dict.fromkeys(reasons))[:20], title, url, level, content_type


def build_programme_candidate_from_api_record(
    record: dict,
    record_path: str,
    source_url: str,
    seed_url: str,
    debug_api_listing_candidates: Optional[list[CrawlApiListingCandidateDiagnostic]] = None,
) -> Optional[CrawlProgrammeCandidate]:
    """
    Convert a generic API/listing JSON record into a CrawlProgrammeCandidate if it is programme-like.
    """
    score, reasons, title, url, level, content_type = score_api_listing_record_as_programme(
        record=record,
        source_url=source_url,
        seed_url=seed_url,
    )

    def append_debug(status: str, reason: str, candidate_kind: str = "", route_kind: str = ""):
        if debug_api_listing_candidates is not None and (title or url or content_type):
            if len(debug_api_listing_candidates) >= 500:
                return
            debug_api_listing_candidates.append(
                CrawlApiListingCandidateDiagnostic(
                    sourceUrl=source_url,
                    apiUrl=source_url,
                    recordPath=record_path,
                    recordTitle=title,
                    recordUrl=url,
                    recordContentType=content_type,
                    status=status,
                    reason=reason,
                    candidateKind=candidate_kind,
                    routeKind=route_kind,
                    confidence=score,
                )
            )

    if api_record_path_is_facet_or_filter(record_path):
        append_debug("rejected", "facet/filter record, not a programme result")
        return None

    title_l = (title or "").strip().lower()
    if title_l in GENERIC_FACET_VALUE_TITLES and not url:
        append_debug("rejected", "generic facet/filter title without URL")
        return None

    is_primary_result = api_record_path_is_primary_search_result(record_path)
    is_nested_non_primary = api_record_path_is_nested_non_primary(record_path)

    if is_nested_non_primary and not url:
        append_debug("rejected", "nested metadata record without URL")
        return None

    if not url:
        append_debug("rejected", "missing URL; not usable as Phase 2 programme candidate")
        return None

    if is_nested_non_primary and not is_primary_result:
        score = max(0, score - 15)
        reasons.append("nested metadata record with URL; lower priority than primary result")

    if score < 60:
        content_type_l = (content_type or "").lower().strip()
        if content_type_l in API_NON_PROGRAMME_CONTENT_TYPE_HINTS_LOWER:
            append_debug("rejected", f"explicit non-programme content type: {content_type_l}")
        else:
            append_debug("rejected", f"score {score} below threshold")
        return None

    if not title:
        append_debug("rejected", "missing programme title")
        return None

    candidate_kind, route_kind, route_reasons = classify_route_kind(
        text=title,
        url=url,
        raw=record,
        source="api",
    )

    if candidate_kind == "source_page":
        if score >= 75 and title:
            candidate_kind = "programme_record_api"
            route_kind = "api_programme_record"
            route_reasons.append("programme-like API record on listing/search page")
        else:
            append_debug("rejected", "classified as source page, not programme record", candidate_kind, route_kind)
            return None

    if candidate_kind == "unknown" and score >= 75 and title:
        candidate_kind = "programme_record_api"
        route_kind = "api_programme_record"
        route_reasons.append("programme-like API record without a detail route")

    if candidate_kind not in {"programme_detail", "programme_record_api"}:
        append_debug("rejected", f"candidateKind={candidate_kind}", candidate_kind, route_kind)
        return None

    all_reasons = list(dict.fromkeys(reasons + route_reasons))[:20]
    level_value = extract_level_from_api_record(record) or normalise_level(f"{title} {level} {url}")

    cand = CrawlProgrammeCandidate(
        name=title,
        url=url,
        level=level_value,
        source="api",
        sourceUrl=source_url,
        confidence=score,
        reasons=all_reasons,
        raw={
            "contentTypeId": content_type,
            "recordPath": record_path,
        },
        candidateKind=candidate_kind,
        routeKind=route_kind,
    )

    append_debug("accepted", "accepted as programme API/listing candidate", candidate_kind, route_kind)
    return cand


def extract_programme_candidates_from_api_json(
    json_obj,
    source_url: str,
    seed_url: str,
    debug_api_listing_candidates: Optional[list[CrawlApiListingCandidateDiagnostic]] = None,
    max_records: int = 5000,
) -> tuple[list[CrawlProgrammeCandidate], int, int]:
    """
    Deterministically extract programme candidates from arbitrary API/listing JSON.
    """
    candidates: list[CrawlProgrammeCandidate] = []
    records_scanned = 0
    records_rejected = 0

    for record_path, record in iter_json_records(
        json_obj,
        path="$",
        max_depth=8,
        max_records=max_records,
    ):
        if not isinstance(record, dict):
            continue

        records_scanned += 1

        cand = build_programme_candidate_from_api_record(
            record=record,
            record_path=record_path,
            source_url=source_url,
            seed_url=seed_url,
            debug_api_listing_candidates=debug_api_listing_candidates,
        )

        if cand:
            candidates.append(cand)
        else:
            records_rejected += 1

    candidates, _removed = deduplicate_programme_candidates(candidates)
    return candidates, records_scanned, records_rejected


def extract_json_objects_from_script_text(script_text: str, max_chars: int = 1_000_000) -> list[dict]:
    """
    Extract JSON-like objects from bounded script text.
    """
    if not script_text:
        return []

    text = script_text[:max_chars].strip()
    results: list[dict] = []

    parsed = safe_parse_json_text(text)
    if isinstance(parsed, dict):
        results.append(parsed)
    elif isinstance(parsed, list):
        results.append({"items": parsed})

    patterns = [
        r"window\.REDUX_DATA\s*=\s*({.*?});",
        r"window\.__INITIAL_STATE__\s*=\s*({.*?});",
        r"window\.__PRELOADED_STATE__\s*=\s*({.*?});",
        r"window\.initialState\s*=\s*({.*?});",
        r"__INITIAL_STATE__\s*=\s*({.*?});",
    ]

    for pattern in patterns:
        for match in re.finditer(pattern, text, flags=re.DOTALL):
            raw = match.group(1)
            obj = safe_parse_json_text(raw)
            if isinstance(obj, dict):
                results.append(obj)

    return results


async def collect_embedded_state_objects_for_api_listing(page) -> list[dict]:
    """
    Collect bounded embedded JSON/state objects from script tags.
    """
    try:
        raw_scripts = await page.evaluate(
            """
            () => Array.from(document.querySelectorAll('script')).map((s, idx) => ({
                index: idx,
                id: s.id || '',
                type: s.type || '',
                text: (s.textContent || '').slice(0, 1000000)
            })).filter(x => x.text && x.text.length > 50)
            """
        )
    except Exception:
        raw_scripts = []

    objects: list[dict] = []
    for script in raw_scripts[:100]:
        text = script.get("text") or ""
        for obj in extract_json_objects_from_script_text(text):
            if isinstance(obj, dict):
                objects.append(obj)
        if len(objects) >= 50:
            break
    return objects


def append_search_api_replay_debug(
    debug_search_api_replay: Optional[list[CrawlSearchApiReplayDiagnostic]],
    source_page_url: str,
    discovered_from: str,
    template_url: str = "",
    replay_url: str = "",
    status: str = "",
    http_status: int = 0,
    candidate_count: int = 0,
    records_scanned: int = 0,
    records_rejected: int = 0,
    reason: str = "",
):
    if debug_search_api_replay is None:
        return
    if len(debug_search_api_replay) >= 500:
        return

    debug_search_api_replay.append(
        CrawlSearchApiReplayDiagnostic(
            sourcePageUrl=source_page_url,
            discoveredFrom=discovered_from,
            templateUrl=template_url,
            replayUrl=replay_url,
            status=status,
            httpStatus=http_status,
            candidateCount=candidate_count,
            recordsScanned=records_scanned,
            recordsRejected=records_rejected,
            reason=reason,
        )
    )


def looks_like_search_api_url(url: str) -> bool:
    """
    Heuristically identify already-observed search/result API endpoints.
    """
    from urllib.parse import parse_qsl

    raw = str(url or "").strip()
    if not raw:
        return False

    try:
        parsed = urlparse(raw)
    except Exception:
        return False

    if parsed.scheme and parsed.scheme not in {"http", "https"}:
        return False

    lower = raw.lower()
    path_l = (parsed.path or "").lower()

    if re.search(r"\.(css|png|jpe?g|gif|webp|svg|woff2?|ttf|otf|mp4|mp3|pdf)(\?|$)", lower):
        return False

    if re.search(r"\.js(\?|$)", lower) and ".json" not in lower:
        return False

    try:
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
    except Exception:
        pairs = []

    query_keys = {str(k).lower() for k, _v in pairs}
    query_blob = " ".join(f"{k}={v}" for k, v in pairs).lower()
    path_search_signal = bool(
        re.search(r"(search|results?|query|finder|catalog|catalogue|courses?|programmes?|programs?)", path_l)
    )
    endpoint_signal = bool(
        path_search_signal
        or "/api/" in path_l
        or path_l.endswith("/api")
    )
    query_structure_signal = bool(
        {"collection", "profile", "query", "q", "start_rank", "num_ranks", "region"} & query_keys
        or any(k.startswith("f.") or k.startswith("gscope") for k in query_keys)
    )
    programme_context_signal = bool(
        re.search(r"(courses?|programmes?|programs?|undergraduate|postgraduate|degree|study)", lower)
        or re.search(r"(courses?|programmes?|programs?|undergraduate|postgraduate|degree|study)", query_blob)
    )

    if path_search_signal and ".json" in path_l:
        return True

    return endpoint_signal and (query_structure_signal or programme_context_signal)


def source_page_is_programme_search_context(source_url: str, source_kind: str = "", text: str = "") -> bool:
    """
    Decide whether a rendered source page is a course/programme search/listing context.
    """
    joined = f"{source_url or ''} {source_kind or ''} {text or ''}".lower()

    if re.search(
        r"(course-search|course-finder|find-a-course|/search/(programmes?|programs?)|"
        r"/courses?/?|/programmes?/?|/programs?/?|catalogue|catalog|"
        r"undergraduate|postgraduate|degree|programme listing|program listing|course listing|"
        r"search programmes|search programs|search courses|find a course)",
        joined,
    ):
        return True

    return any(
        token in joined
        for token in [
            "programme_search",
            "course_listing",
            "programme_listing",
            "undergraduate_listing",
            "postgraduate_listing",
            "listing_page",
            "search_page",
        ]
    )


def normalise_search_api_template_url(url: str, source_page_url: str = "") -> str:
    """
    Normalize observed API templates for deterministic dedupe.
    """
    from urllib.parse import parse_qsl, urlencode, urljoin, urlunparse

    try:
        absolute = urljoin(source_page_url or "", str(url or "").strip())
        parsed = urlparse(absolute)
        if not parsed.netloc:
            return ""

        volatile_keys = {
            "_",
            "cache",
            "cachebuster",
            "cb",
            "callback",
            "timestamp",
            "ts",
            "t",
        }
        paging_keys = {
            "start",
            "start_rank",
            "page",
            "offset",
            "num_ranks",
            "rows",
            "limit",
            "per_page",
            "perpage",
        }
        pairs = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if k.lower() not in volatile_keys and k.lower() not in paging_keys
        ]
        query = urlencode(pairs).replace("~", "%7E")
        return urlunparse((
            parsed.scheme or "https",
            parsed.netloc.lower(),
            parsed.path,
            "",
            query,
            "",
        ))
    except Exception:
        return str(url or "").strip()


def extract_search_api_templates_from_urls(
    urls: list[str],
    source_page_url: str = "",
    discovered_from: str = "captured_api",
) -> list[dict]:
    """
    Extract unique replay templates from already-observed API URLs.
    """
    from urllib.parse import urljoin

    templates: list[dict] = []
    seen: set[str] = set()

    for raw_url in urls or []:
        candidate_url = str(raw_url or "").strip()
        if not candidate_url:
            continue

        if candidate_url.startswith("//"):
            candidate_url = "https:" + candidate_url
        elif candidate_url.startswith("/") and source_page_url:
            candidate_url = urljoin(source_page_url, candidate_url)

        if not looks_like_search_api_url(candidate_url):
            continue

        template_url = normalise_search_api_template_url(candidate_url, source_page_url)
        key = normalise_crawl_url(template_url)
        if not template_url or key in seen:
            continue
        seen.add(key)
        templates.append({
            "templateUrl": template_url,
            "discoveredFrom": discovered_from,
        })

    return templates


def extract_search_api_templates_from_script_text(
    script_text: str,
    source_page_url: str = "",
) -> list[dict]:
    """
    Extract search API URL templates from bounded script text without executing JS.
    """
    from urllib.parse import urljoin

    if not script_text:
        return []

    text = script_text[:500_000]
    raw_values: list[str] = []

    for pattern in [
        r"""new\s+URL\(\s*["'`]([^"'`]+)["'`]""",
        r"""["'`]([^"'`<>\s]{8,700})["'`]""",
        r"""(https?:\\?/\\?/[^"'`\s<>)]+)""",
    ]:
        for match in re.finditer(pattern, text, flags=re.IGNORECASE):
            raw_values.append(match.group(1))

    candidate_urls: list[str] = []
    for raw in raw_values:
        value = html.unescape(str(raw or "").strip())
        value = value.replace("\\/", "/").replace("\\u0026", "&")
        value = value.strip(");,")
        if not value:
            continue

        if value.startswith("//"):
            candidate = "https:" + value
        elif value.startswith(("http://", "https://")):
            candidate = value
        elif value.startswith("/") and source_page_url:
            candidate = urljoin(source_page_url, value)
        else:
            continue

        candidate_urls.append(candidate)

    return extract_search_api_templates_from_urls(
        candidate_urls,
        source_page_url=source_page_url,
        discovered_from="script_bundle",
    )


def collect_search_api_url_strings_from_json(obj, source_page_url: str, max_values: int = 100) -> list[str]:
    """
    Collect search API URL strings embedded in JSON/state objects.
    """
    from urllib.parse import urljoin

    urls: list[str] = []

    def walk(value, depth=0):
        if depth > 6 or len(urls) >= max_values:
            return

        if isinstance(value, str):
            raw = html.unescape(value.strip()).replace("\\/", "/").replace("\\u0026", "&")
            if raw.startswith("//"):
                candidate = "https:" + raw
            elif raw.startswith(("http://", "https://")):
                candidate = raw
            elif raw.startswith("/") and source_page_url:
                candidate = urljoin(source_page_url, raw)
            else:
                return

            if looks_like_search_api_url(candidate):
                urls.append(candidate)
        elif isinstance(value, dict):
            for child in value.values():
                walk(child, depth + 1)
        elif isinstance(value, list):
            for child in value[:100]:
                walk(child, depth + 1)

    walk(obj)
    return urls


def derive_programme_search_api_replay_urls(
    template_url: str,
    source_page_url: str,
    request: CrawlRequest,
    source_kind: str = "",
    source_text: str = "",
) -> list[str]:
    """
    Derive bounded programme/course search API replay URLs from an observed template.
    """
    from urllib.parse import parse_qsl, urlencode, urljoin, urlunparse

    max_urls = int(getattr(request, "max_replayed_search_api_urls", 0) or 0)
    if max_urls <= 0:
        return []

    try:
        template_absolute = urljoin(source_page_url or "", template_url)
        parsed = urlparse(template_absolute)
        source_parsed = urlparse(source_page_url or "")
    except Exception:
        return []

    if not parsed.netloc:
        return []

    base_params: dict[str, str] = {}
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        key_l = key.lower()
        if key_l in {"_", "cache", "cachebuster", "cb", "callback", "timestamp", "ts", "t"}:
            continue
        if key_l in {"start", "start_rank", "page", "offset", "num_ranks", "rows", "limit", "per_page", "perpage"}:
            continue
        base_params[key] = value

    copy_exact = {"gscope1", "region", "profile", "collection", "query", "q"}
    for key, value in parse_qsl(source_parsed.query, keep_blank_values=True):
        key_l = key.lower()
        if key_l in copy_exact or key_l.startswith("f.") or key_l.startswith("gscope"):
            base_params[key] = value

    def find_key(name: str) -> str:
        for existing in base_params:
            if existing.lower() == name.lower():
                return existing
        return name

    def get_param(name: str) -> str:
        for existing, value in base_params.items():
            if existing.lower() == name.lower():
                return value
        return ""

    programme_context = source_page_is_programme_search_context(source_page_url, source_kind, source_text)
    collection_key = find_key("collection")
    collection_value = get_param("collection")
    collection_variants: list[str] = []
    if collection_value:
        if programme_context and "~sp-news" in collection_value.lower():
            for replacement in ["~sp-programmes", "~sp-courses", "~sp-programs"]:
                collection_variants.append(
                    re.sub(r"~sp-news", replacement, collection_value, flags=re.IGNORECASE)
                )
        else:
            collection_variants.append(collection_value)
    else:
        collection_variants.append("")

    profile_key = find_key("profile")
    profile_value = get_param("profile")
    profile_variants: list[str] = []
    profile_l = profile_value.lower()
    if profile_l in {"programmes", "programs", "courses"}:
        profile_variants.append(profile_value)
    if programme_context:
        for variant in ["programmes", "courses", "programs"]:
            if variant not in {v.lower() for v in profile_variants}:
                profile_variants.append(variant)
    elif profile_value:
        profile_variants.append(profile_value)
    else:
        profile_variants.append("")

    max_pages = max(1, min(5, int(getattr(request, "max_replayed_search_pages", 1) or 1)))
    num_ranks = max(5, min(50, int(getattr(request, "search_api_num_ranks", 12) or 12)))

    replay_urls: list[str] = []
    seen: set[str] = set()

    for collection in collection_variants:
        for profile in profile_variants:
            for page_index in range(max_pages):
                params = dict(base_params)
                if collection:
                    params[collection_key] = collection
                if profile:
                    params[profile_key] = profile
                params["start_rank"] = str(1 + (page_index * num_ranks))
                params["num_ranks"] = str(num_ranks)

                query = urlencode(list(params.items()), doseq=True).replace("~", "%7E")
                replay_url = urlunparse((
                    parsed.scheme or "https",
                    parsed.netloc,
                    parsed.path,
                    "",
                    query,
                    "",
                ))
                key = normalise_crawl_url(replay_url)
                if key in seen:
                    continue
                seen.add(key)
                replay_urls.append(replay_url)
                if len(replay_urls) >= max_urls:
                    return replay_urls

    return replay_urls


def normalise_search_api_replay_url_key(url: str) -> str:
    """
    Normalize meaningful replay URL parts so duplicate derived URLs collapse.
    """
    from urllib.parse import parse_qsl, urlencode, urlunparse

    try:
        parsed = urlparse(str(url or "").strip())
        kept: list[tuple[str, str]] = []
        for key, value in parse_qsl(parsed.query, keep_blank_values=True):
            key_l = str(key).lower()
            keep = (
                key_l in {"collection", "profile", "gscope1", "start_rank", "num_ranks", "level"}
                or key_l.startswith("gscope")
                or key_l.startswith("f.level")
                or key_l == "f.level|level"
            )
            if keep:
                kept.append((key, value))

        kept.sort(key=lambda item: item[0].lower())
        query = urlencode(kept).replace("~", "%7E")
        return urlunparse((
            parsed.scheme.lower() or "https",
            parsed.netloc.lower(),
            parsed.path,
            "",
            query,
            "",
        ))
    except Exception:
        return normalise_crawl_url(url)


def rank_search_api_replay_url(
    replay_url: str,
    source_page_url: str,
    source_kind: str = "",
    source_text: str = "",
) -> int:
    """
    Rank derived search replay URLs by likelihood of programme/course results.
    """
    lower = (replay_url or "").lower()
    score = 0

    if "profile=programmes" in lower or "profile=courses" in lower:
        score += 80

    if "sp-programmes" in lower or "sp-courses" in lower:
        score += 80

    if "f.level" in lower or "gscope" in lower:
        score += 25

    if source_page_is_programme_search_context(source_page_url, source_kind, source_text):
        score += 20

    if "start_rank=1" in lower:
        score += 10

    if "profile=news" in lower or "sp-news" in lower:
        score -= 100

    if re.search(r"(article|blog|events?|news)", lower):
        score -= 40

    return score


def dedupe_and_rank_search_api_replay_urls(
    replay_items: list[tuple[str, dict]],
    source_candidate: CrawlSourcePageCandidate,
    limit: int,
) -> list[tuple[str, dict]]:
    """
    Deduplicate by meaningful query parts and keep the highest-value replay URLs.
    """
    if limit <= 0:
        return []

    best_by_key: dict[str, tuple[int, str, dict]] = {}
    for replay_url, template in replay_items:
        key = normalise_search_api_replay_url_key(replay_url)
        score = rank_search_api_replay_url(
            replay_url=replay_url,
            source_page_url=source_candidate.url,
            source_kind=source_candidate.sourceKind,
            source_text=source_candidate.text,
        )

        existing = best_by_key.get(key)
        if existing is None or score > existing[0]:
            best_by_key[key] = (score, replay_url, template)

    ranked = sorted(best_by_key.values(), key=lambda item: item[0], reverse=True)
    if any(score >= 80 for score, _url, _template in ranked):
        ranked = [
            item for item in ranked
            if item[0] >= 0
        ]

    return [
        (url, template)
        for _score, url, template in ranked[:limit]
    ]


async def replay_search_api_url(replay_url: str, source_page_url: str):
    """
    Fetch a derived search API URL and return parsed JSON, status, and reason.
    """
    timeout = httpx.Timeout(8.0, connect=4.0)
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json,text/json,*/*",
        "Referer": source_page_url or "",
    }

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=headers) as client:
            response = await client.get(replay_url)
    except Exception as e:
        return None, 0, f"request failed: {str(e)[:120]}"

    status_code = int(getattr(response, "status_code", 0) or 0)
    if status_code < 200 or status_code >= 300:
        return None, status_code, f"http {status_code}"

    content_type = response.headers.get("content-type", "")
    body = response.text[:1_000_000]
    stripped = body.strip()
    if "json" not in content_type.lower() and not stripped.startswith(("{", "[")):
        return None, status_code, "non-json response"

    json_obj = safe_parse_json_text(stripped)
    if json_obj is None:
        return None, status_code, "json parse failed"

    return json_obj, status_code, ""


async def inspect_listing_scripts_for_search_api_templates(
    page,
    source_page_url: str,
    request: CrawlRequest,
    debug_search_api_replay: Optional[list[CrawlSearchApiReplayDiagnostic]] = None,
) -> list[dict]:
    """
    Fetch a bounded set of loaded listing/search script bundles and scan for API templates.
    """
    max_scripts = int(getattr(request, "max_listing_scripts_to_inspect", 0) or 0)
    if max_scripts <= 0:
        return []

    try:
        script_urls = await page.evaluate(
            """
            () => Array.from(document.querySelectorAll('script[src]'))
                .map(s => s.src || '')
                .filter(Boolean)
            """
        )
    except Exception:
        script_urls = []

    selected: list[str] = []
    seen: set[str] = set()
    for script_url in script_urls:
        value = str(script_url or "").strip()
        if not value:
            continue
        if not re.search(r"(listing|search|course|programme|program|app)", value, re.IGNORECASE):
            continue
        key = normalise_crawl_url(value)
        if key in seen:
            continue
        seen.add(key)
        selected.append(value)
        if len(selected) >= max_scripts:
            break

    if not selected:
        return []

    templates: list[dict] = []
    timeout = httpx.Timeout(8.0, connect=4.0)
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/javascript,text/javascript,text/plain,*/*",
        "Referer": source_page_url or "",
    }

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=headers) as client:
        for script_url in selected:
            try:
                response = await client.get(script_url)
            except Exception as e:
                append_search_api_replay_debug(
                    debug_search_api_replay,
                    source_page_url=source_page_url,
                    discovered_from="script_bundle",
                    template_url=script_url,
                    status="failed",
                    reason=f"script fetch failed: {str(e)[:100]}",
                )
                continue

            if response.status_code < 200 or response.status_code >= 300:
                append_search_api_replay_debug(
                    debug_search_api_replay,
                    source_page_url=source_page_url,
                    discovered_from="script_bundle",
                    template_url=script_url,
                    status="failed",
                    http_status=int(response.status_code),
                    reason=f"script http {response.status_code}",
                )
                continue

            script_templates = extract_search_api_templates_from_script_text(
                response.text[:500_000],
                source_page_url=source_page_url,
            )
            if not script_templates:
                append_search_api_replay_debug(
                    debug_search_api_replay,
                    source_page_url=source_page_url,
                    discovered_from="script_bundle",
                    template_url=script_url,
                    status="skipped",
                    http_status=int(response.status_code),
                    reason="no search API templates in inspected script",
                )
                continue

            templates.extend(script_templates)

    return templates


async def collect_search_ui_diagnostics(page) -> tuple[list[CrawlSearchFormDiagnostic], list[CrawlInputDiagnostic], list[CrawlButtonDiagnostic]]:
    """
    Collect forms, inputs, selects, and buttons that may control programme search/filtering.

    This is diagnostic only.
    It does not submit forms or click filters.
    """
    try:
        raw = await page.evaluate(
            """
            () => {
                const clean = s => (s || '').replace(/\\s+/g, ' ').trim().slice(0, 500);

                const forms = Array.from(document.querySelectorAll('form')).map(form => ({
                    action: form.action || '',
                    method: form.method || '',
                    id: form.id || '',
                    className: String(form.className || ''),
                    text: clean(form.innerText || form.textContent || ''),
                    inputs: Array.from(form.querySelectorAll('input')).map(i => ({
                        tag: 'input',
                        type: i.type || '',
                        name: i.name || '',
                        id: i.id || '',
                        placeholder: i.placeholder || '',
                        value: i.value || '',
                        ariaLabel: i.getAttribute('aria-label') || '',
                        text: ''
                    })).slice(0, 30),
                    selects: Array.from(form.querySelectorAll('select')).map(s => ({
                        tag: 'select',
                        name: s.name || '',
                        id: s.id || '',
                        ariaLabel: s.getAttribute('aria-label') || '',
                        value: s.value || '',
                        options: Array.from(s.options || []).map(o => clean(o.textContent || o.value || '')).slice(0, 50)
                    })).slice(0, 20),
                    buttons: Array.from(form.querySelectorAll('button, input[type=submit], input[type=button]')).map(b => ({
                        tag: b.tagName.toLowerCase(),
                        type: b.type || '',
                        text: clean(b.innerText || b.textContent || b.value || ''),
                        ariaLabel: b.getAttribute('aria-label') || '',
                        id: b.id || '',
                        className: String(b.className || '')
                    })).slice(0, 30)
                })).slice(0, 20);

                const inputs = Array.from(document.querySelectorAll('input, select, textarea'))
                    .map(i => ({
                        tag: i.tagName.toLowerCase(),
                        type: i.type || '',
                        name: i.name || '',
                        id: i.id || '',
                        placeholder: i.placeholder || '',
                        value: i.value || '',
                        ariaLabel: i.getAttribute('aria-label') || '',
                        text: clean(i.innerText || i.textContent || '')
                    }))
                    .filter(x => {
                        const joined = `${x.type} ${x.name} ${x.id} ${x.placeholder} ${x.ariaLabel} ${x.text}`.toLowerCase();
                        return joined.includes('search') ||
                               joined.includes('course') ||
                               joined.includes('programme') ||
                               joined.includes('program') ||
                               joined.includes('subject') ||
                               joined.includes('level') ||
                               joined.includes('location') ||
                               joined.includes('keyword') ||
                               joined.includes('filter');
                    })
                    .slice(0, 100);

                const buttons = Array.from(document.querySelectorAll('button, [role=button], input[type=submit], input[type=button], a.button, .btn'))
                    .map(b => ({
                        tag: b.tagName.toLowerCase(),
                        type: b.type || '',
                        text: clean(b.innerText || b.textContent || b.value || ''),
                        ariaLabel: b.getAttribute('aria-label') || '',
                        id: b.id || '',
                        className: String(b.className || '')
                    }))
                    .filter(x => {
                        const joined = `${x.type} ${x.text} ${x.ariaLabel} ${x.id} ${x.className}`.toLowerCase();
                        return joined.includes('search') ||
                               joined.includes('filter') ||
                               joined.includes('apply') ||
                               joined.includes('find') ||
                               joined.includes('show') ||
                               joined.includes('course') ||
                               joined.includes('programme') ||
                               joined.includes('program') ||
                               joined.includes('subject') ||
                               joined.includes('level');
                    })
                    .slice(0, 100);

                return { forms, inputs, buttons };
            }
            """
        )
    except Exception:
        raw = {"forms": [], "inputs": [], "buttons": []}

    forms = []
    for f in raw.get("forms", []):
        try:
            forms.append(CrawlSearchFormDiagnostic(**f))
        except Exception:
            pass

    inputs = []
    for i in raw.get("inputs", []):
        try:
            inputs.append(CrawlInputDiagnostic(**i))
        except Exception:
            pass

    buttons = []
    for b in raw.get("buttons", []):
        try:
            buttons.append(CrawlButtonDiagnostic(**b))
        except Exception:
            pass

    return forms, inputs, buttons


def score_embedded_json_text(text: str) -> int:
    """
    Score script/embedded JSON text for programme/search relevance.
    """
    lower = (text or "").lower()
    if not lower:
        return 0

    score = 0

    for kw in [
        "programme", "programmes", "program", "programs",
        "course", "courses", "degree", "undergraduate",
        "postgraduate", "qualification", "studyLevel",
        "study level", "subject", "location", "campus",
        "tuition", "duration", "intake", "search/programmes",
        "search/programs", "api", "results",
    ]:
        if kw.lower() in lower:
            score += 5

    if re.search(r"\b(ba|bsc|beng|ma|msc|mba|llm|phd|pgdip|pgcert)\b", lower):
        score += 20

    if "{" in text and "}" in text and ":" in text:
        score += 10

    return score


async def collect_embedded_json_diagnostics(page) -> list[CrawlEmbeddedJsonDiagnostic]:
    """
    Inspect script tags for embedded state/JSON that may contain programme data
    or API/search configuration.

    Diagnostic only.
    """
    try:
        raw_scripts = await page.evaluate(
            """
            () => Array.from(document.querySelectorAll('script')).map((s, idx) => ({
                index: idx,
                id: s.id || '',
                type: s.type || '',
                text: (s.textContent || '').slice(0, 20000)
            })).filter(x => x.text && x.text.length > 100)
            """
        )
    except Exception:
        raw_scripts = []

    results: list[CrawlEmbeddedJsonDiagnostic] = []

    for script in raw_scripts:
        text = script.get("text") or ""
        score = score_embedded_json_text(text)

        if score < 15:
            continue

        source = script.get("id") or script.get("type") or f"script[{script.get('index', '')}]"

        lower = text.lower()
        key_hint = ""
        for hint in [
            "__next_data__",
            "programme",
            "programmes",
            "courses",
            "search/programmes",
            "api",
            "results",
            "studyLevel",
            "qualification",
        ]:
            if hint.lower() in lower:
                key_hint = hint
                break

        preview = re.sub(r"\s+", " ", text).strip()[:1200]

        results.append(CrawlEmbeddedJsonDiagnostic(
            source=source,
            keyHint=key_hint,
            textPreview=preview,
            score=score,
        ))

    results.sort(key=lambda x: x.score, reverse=True)
    return results[:20]


def score_programme_text_block(text: str) -> int:
    """
    Score visible DOM text blocks for programme-title/card likelihood.
    """
    if not text:
        return 0

    clean = " ".join(text.split())
    lower = clean.lower()

    if len(clean) < 8 or len(clean) > 1200:
        return 0

    reject_bits = [
        "privacy", "cookie", "accessibility", "linkedin", "facebook",
        "instagram", "youtube", "contact us", "follow us", "newsletter",
        "why study at", "international students", "fees and funding",
        "student support", "campus tours", "open days", "offer holders",
    ]

    if any(bit in lower for bit in reject_bits):
        return 0

    score = 0

    if CRAWL_DEGREE_IN_TEXT.search(clean):
        score += 35

    for kw in [
        "bachelor", "master", "degree", "honours", "undergraduate",
        "postgraduate", "foundation", "diploma", "certificate",
        "mba", "msc", "bsc", "ba (hons)", "phd",
    ]:
        if kw in lower:
            score += 10

    for detail_kw in [
        "duration", "location", "campus", "full-time", "part-time",
        "online", "intake", "start date", "ucas", "fees",
    ]:
        if detail_kw in lower:
            score += 4

    return score


async def collect_programme_text_blocks(page) -> list[CrawlProgrammeTextBlockDiagnostic]:
    """
    Collect visible programme-like DOM blocks that may not be anchors.

    This is a diagnostic fallback for JS/card-based listing pages.
    It does not extract final programmes.
    """
    try:
        raw_blocks = await page.evaluate(
            """
            () => {
                const clean = s => (s || '').replace(/\\s+/g, ' ').trim();

                const selectors = [
                    '[class*="course"]',
                    '[class*="programme"]',
                    '[class*="program"]',
                    '[class*="card"]',
                    '[class*="result"]',
                    '[class*="listing"]',
                    '[class*="search"]',
                    'article',
                    'li',
                    'section',
                    'div'
                ];

                const seen = new Set();
                const out = [];

                for (const sel of selectors) {
                    for (const el of Array.from(document.querySelectorAll(sel))) {
                        if (out.length >= 300) break;

                        const rect = el.getBoundingClientRect();
                        const style = window.getComputedStyle(el);

                        if (style.display === 'none' || style.visibility === 'hidden') continue;
                        if (rect.width < 50 || rect.height < 20) continue;

                        const text = clean(el.innerText || el.textContent || '');
                        if (!text || text.length < 8 || text.length > 1200) continue;

                        const key = text.slice(0, 200);
                        if (seen.has(key)) continue;
                        seen.add(key);

                        let nearbyHref = '';
                        const a = el.querySelector('a[href]');
                        if (a) nearbyHref = a.href || '';

                        out.push({
                            text: text.slice(0, 1200),
                            tag: el.tagName.toLowerCase(),
                            className: String(el.className || '').slice(0, 300),
                            id: el.id || '',
                            nearbyHref
                        });
                    }
                }

                return out;
            }
            """
        )
    except Exception:
        raw_blocks = []

    results: list[CrawlProgrammeTextBlockDiagnostic] = []

    for block in raw_blocks:
        text = block.get("text") or ""
        score = score_programme_text_block(text)

        if score < 20:
            continue

        try:
            results.append(CrawlProgrammeTextBlockDiagnostic(
                text=text,
                tag=block.get("tag") or "",
                className=block.get("className") or "",
                id=block.get("id") or "",
                nearbyHref=block.get("nearbyHref") or "",
                score=score,
            ))
        except Exception:
            pass

    results.sort(key=lambda x: x.score, reverse=True)
    return results[:50]


def normalise_candidate_name(name: str) -> str:
    """
    Normalize programme candidate names for deduplication.
    """
    if not name:
        return ""
    value = str(name)
    value = re.sub(r"\s+", " ", value).strip().lower()
    value = re.sub(r"\s+[|\-\u2013\u2014]\s+.*$", "", value)
    return value


def normalise_candidate_url(url: str, base_url: str = "") -> str:
    """
    Normalize candidate URLs for deduplication.

    Keeps scheme/domain/path.
    Strips fragments.
    Strips trailing slash.
    Preserves query only if path alone is empty or generic.
    """
    if not url:
        return ""

    from urllib.parse import urljoin, urlparse

    try:
        absolute = urljoin(base_url, url) if base_url else url
        parsed = urlparse(absolute.strip())
        scheme = (parsed.scheme or "https").lower()
        netloc = parsed.netloc.lower().replace("www.", "")
        path = parsed.path.rstrip("/").lower()

        if not netloc and base_url:
            base = urlparse(base_url)
            netloc = base.netloc.lower().replace("www.", "")

        normalised = f"{scheme}://{netloc}{path}"
        generic_paths = {
            "",
            "/",
            "/search",
            "/search/programmes",
            "/search/programs",
            "/courses",
            "/course",
            "/programmes",
            "/programme",
            "/programs",
            "/program",
            "/find-a-course",
            "/course-search",
            "/programme-search",
            "/program-search",
        }
        if parsed.query and (not path or path in generic_paths):
            normalised = f"{normalised}?{parsed.query.lower()}"
        return normalised.rstrip("/")
    except Exception:
        return str(url).strip().lower().rstrip("/")


def title_case_course_slug(slug: str) -> str:
    """
    Convert a programme slug into a displayable title while preserving common awards.
    """
    if not slug:
        return ""

    value = re.sub(r"[-_]+", " ", unquote(str(slug))).strip()
    value = re.sub(r"\s+", " ", value)
    if not value:
        return ""

    value = value.title()
    award_replacements = {
        " Ba ": " BA ",
        " Bsc ": " BSc ",
        " Llb ": " LLB ",
        " Beng ": " BEng ",
        " Meng ": " MEng ",
        " Ma ": " MA ",
        " Msc ": " MSc ",
        " Mba ": " MBA ",
        " Mres ": " MRes ",
        " Fda ": " FdA ",
        " Fdsc ": " FdSc ",
        " Hnd ": " HND ",
        " Hnc ": " HNC ",
        " Pgdip ": " PGDip ",
        " Pgcert ": " PGCert ",
    }
    padded = f" {value} "
    for old, new in award_replacements.items():
        padded = padded.replace(old, new)
    return format_award_parentheses(padded.strip())


def format_award_parentheses(title: str) -> str:
    """
    Preserve the common UK honours award style when a slug or loose text yields
    BA Hons/BSc Hons/etc. Do not rewrite full "Honours" awards.
    """
    if not title:
        return ""

    canonical = {
        "ba": "BA",
        "bsc": "BSc",
        "bba": "BBA",
        "llb": "LLB",
        "beng": "BEng",
        "ma": "MA",
    }

    def repl(match: re.Match) -> str:
        award = canonical.get(match.group(1).lower(), match.group(1))
        return f"{award} (Hons)"

    formatted = re.sub(
        r"\b(BA|BSc|BBA|LLB|BEng|MA)\s+Hons\b",
        repl,
        str(title),
        flags=re.IGNORECASE,
    )
    return re.sub(
        r"\b(Foundation\s+Degree|Degree)\s+\(?\s*(FdA|FdSc)(?:\s*\))?",
        lambda match: f"{match.group(1)} ({canonicalise_foundation_award(match.group(2))})",
        formatted,
        flags=re.IGNORECASE,
    )


def canonicalise_foundation_award(value: str) -> str:
    lower = str(value or "").lower()
    if lower == "fda":
        return "FdA"
    if lower == "fdsc":
        return "FdSc"
    return str(value or "").strip()


def course_title_from_url_slug(url: str) -> str:
    try:
        parsed = urlparse(str(url or "").strip())
        segments = [seg for seg in parsed.path.split("/") if seg]
        if not segments:
            return ""
        return title_case_course_slug(segments[-1])
    except Exception:
        return ""


def is_polluted_course_title(name: str) -> bool:
    """
    True when a candidate display name includes card/listing metadata.
    """
    value = " ".join(str(name or "").split()).strip()
    if not value:
        return False
    return bool(COURSE_TITLE_POLLUTION_RE.search(value))


def strip_course_title_metadata(value: str) -> str:
    if not value:
        return ""
    cleaned = " ".join(str(value).split()).strip()
    cleaned = COURSE_CARD_METADATA_LABEL_RE.split(cleaned, maxsplit=1)[0].strip()
    cleaned = re.sub(
        r"^(undergraduate|postgraduate|short course|research)\s+",
        "",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    return format_award_parentheses(cleaned)


DELIVERY_METADATA_RE = re.compile(
    r"\b(campus[-\s]?based|online|blended|full[-\s]?time|part[-\s]?time)\b",
    re.IGNORECASE,
)

TRAILING_LANGUAGE_METADATA_RE = re.compile(
    r"([,|;/]\s*)?(english|spanish|french)\s*$",
    re.IGNORECASE,
)

LIKELY_LOCATION_SUFFIXES = {
    "madrid",
    "valencia",
    "malaga",
    "canarias",
    "alicante",
    "barcelona",
    "paris",
    "london",
    "campus",
}


def normalize_metadata_token(value: str) -> str:
    token = unicodedata.normalize("NFKD", str(value or ""))
    token = "".join(ch for ch in token if not unicodedata.combining(ch))
    token = re.sub(r"[^a-z0-9]+", " ", token.lower()).strip()
    return " ".join(token.split())


def is_likely_location_suffix(value: str) -> bool:
    token = normalize_metadata_token(value)
    if not token:
        return False
    return token in LIKELY_LOCATION_SUFFIXES


def strip_trailing_delivery_metadata(name: str, raw_text: str = "") -> str:
    value = " ".join(str(name or "").split()).strip()
    if not value:
        return ""

    if not (
        PROGRAMME_CANDIDATE_TITLE_DEGREE_RE.search(value)
        or re.search(r"\b(bachelor|master|degree|diploma|certificate|foundation|phd|doctorate)\b", value, re.IGNORECASE)
    ):
        return value

    match = DELIVERY_METADATA_RE.search(value)
    if match and match.start() >= 10:
        value = value[:match.start()].strip(" ,;|-")

    # Treat trailing language words as metadata only when they are separated
    # from the title or accompanied by other delivery metadata in the raw card.
    raw_has_delivery = bool(DELIVERY_METADATA_RE.search(raw_text or ""))
    if raw_has_delivery or re.search(r"[,|;/]\s*(english|spanish|french)\s*$", value, re.IGNORECASE):
        value = TRAILING_LANGUAGE_METADATA_RE.sub("", value).strip(" ,;|-")

    return value


def strip_trailing_location_list(name: str) -> str:
    value = " ".join(str(name or "").split()).strip()
    if not value:
        return ""

    if not (
        PROGRAMME_CANDIDATE_TITLE_DEGREE_RE.search(value)
        or re.search(r"\b(bachelor|master|degree|diploma|certificate|foundation|phd|doctorate)\b", value, re.IGNORECASE)
    ):
        return value

    parts = [part.strip() for part in value.split(",")]
    if len(parts) > 1:
        while len(parts) > 1 and is_likely_location_suffix(parts[-1]):
            parts.pop()
        value = ", ".join(parts).strip()

    # After removing comma-separated locations, remove one final location word
    # that may have appeared before the first comma.
    words = value.split()
    while len(words) >= 2 and is_likely_location_suffix(words[-1]):
        words.pop()
        value = " ".join(words).strip()

    return value


def clean_listing_metadata_from_candidate_name(
    name: str,
    raw_text: str = "",
    url: str = "",
) -> str:
    """
    Clean display names polluted by listing-card metadata, without changing URLs.
    """
    value = " ".join(str(name or "").split()).strip()
    if not value:
        return ""

    cleaned = strip_trailing_delivery_metadata(value, raw_text)
    cleaned = strip_trailing_location_list(cleaned)
    cleaned = format_award_parentheses(cleaned)

    if cleaned and len(cleaned) >= 4:
        return cleaned
    return value


def extract_course_title_from_card_text(text: str, url: Optional[str] = None) -> str:
    """
    Extract a clean programme title from course-card text.

    The card may be line-oriented or a single whitespace-normalized text block.
    If it is too noisy, fall back to a title derived from the URL slug.
    """
    raw = str(text or "").strip()
    fallback = course_title_from_url_slug(url or "")

    if not raw:
        return fallback

    raw_lines = [" ".join(line.split()).strip() for line in raw.splitlines()]
    lines = [line for line in raw_lines if line]

    if len(lines) <= 1:
        compact = " ".join(raw.split()).strip()
        compact = re.sub(
            r"^(undergraduate|postgraduate|short course|research)\s+",
            "",
            compact,
            flags=re.IGNORECASE,
        ).strip()
        title = COURSE_CARD_METADATA_LABEL_RE.split(compact, maxsplit=1)[0].strip()
        title = strip_course_title_metadata(title)
        if title and not is_polluted_course_title(title):
            return format_award_parentheses(title)
        return fallback or title

    title_parts: list[str] = []

    for line in lines:
        if COURSE_CARD_LEVEL_LABEL_RE.match(line):
            if not title_parts:
                continue
            if line.lower() != "foundation":
                continue

        if COURSE_CARD_METADATA_LABEL_RE.search(line):
            before_meta = COURSE_CARD_METADATA_LABEL_RE.split(line, maxsplit=1)[0].strip()
            if before_meta:
                title_parts.append(before_meta)
            break

        if COURSE_CARD_AWARD_LINE_RE.match(line):
            title_parts.append(line)
            break

        title_parts.append(line)

        if re.search(r"\b(BA|BSc|LLB|BEng|MEng|MA|MSc|MBA|FdA|FdSc)\b(?:\s*(\((Hons|Honours)\)|Honours\b|Hons\b))?", line, re.IGNORECASE):
            break

        if len(title_parts) >= 3:
            break

    title = strip_course_title_metadata(" ".join(title_parts))
    title = re.sub(r"\s+", " ", title).strip(" -|")

    if not title or is_polluted_course_title(title) or len(title) > 180:
        return fallback or title[:180].strip()

    return format_award_parentheses(title)


def programme_name_cleanliness_score(name: str, url: Optional[str] = None) -> int:
    value = " ".join(str(name or "").split()).strip()
    if not value:
        return -100

    lower = value.lower()
    score = 0

    if is_polluted_course_title(value):
        score -= 80

    if PROGRAMME_CANDIDATE_TITLE_DEGREE_RE.search(value):
        score += 35

    if COURSE_AWARD_OR_PROGRAMME_SIGNAL_RE.search(value.replace(" ", "-")):
        score += 15

    if 8 <= len(value) <= 120:
        score += 20
    elif len(value) > 180:
        score -= 30

    if lower in {"undergraduate", "postgraduate", "courses", "course", "programmes", "programs", "study"}:
        score -= 50

    score -= max(0, len(value) - 90) // 10
    return score


def candidate_preferred_programme_name(candidate: CrawlProgrammeCandidate) -> str:
    """
    Prefer clean human-authored candidate text over generated URL-slug fallback.
    """
    if not candidate:
        return ""

    url = getattr(candidate, "url", "") or getattr(candidate, "resolvedUrl", "") or ""
    raw = getattr(candidate, "raw", {}) or {}
    raw_text = ""
    if isinstance(raw, dict):
        raw_text = str(raw.get("rawText") or "").strip()

    source = (getattr(candidate, "source", "") or "").lower()
    if source == "anchor" and raw_text:
        raw_title = extract_course_title_from_card_text(raw_text, None)
        if raw_title and not is_polluted_course_title(raw_title):
            return clean_listing_metadata_from_candidate_name(raw_title, raw_text)

    name = getattr(candidate, "name", "") or ""
    title = extract_course_title_from_card_text(name, url) if name else ""
    return clean_listing_metadata_from_candidate_name(title or name, raw_text, url)


def choose_cleaner_programme_name(existing: str, incoming: str, url: Optional[str] = None) -> str:
    """
    Pick the best display name when duplicate candidates share a resolved URL.
    """
    existing_clean = extract_course_title_from_card_text(existing, url) if existing else ""
    incoming_clean = extract_course_title_from_card_text(incoming, url) if incoming else ""

    if not existing_clean:
        return incoming_clean
    if not incoming_clean:
        return existing_clean

    slug_title = course_title_from_url_slug(url or "")
    slug_key = normalise_candidate_name(slug_title)
    existing_key = normalise_candidate_name(existing_clean)
    incoming_key = normalise_candidate_name(incoming_clean)

    if slug_key:
        existing_is_slug = existing_key == slug_key
        incoming_is_slug = incoming_key == slug_key
        if incoming_is_slug and not existing_is_slug and not is_polluted_course_title(existing_clean):
            return existing_clean
        if existing_is_slug and not incoming_is_slug and not is_polluted_course_title(incoming_clean):
            return incoming_clean

    existing_score = programme_name_cleanliness_score(existing_clean, url)
    incoming_score = programme_name_cleanliness_score(incoming_clean, url)

    if incoming_score > existing_score:
        return incoming_clean
    if existing_score > incoming_score:
        return existing_clean

    existing_has_award = bool(PROGRAMME_CANDIDATE_TITLE_DEGREE_RE.search(existing_clean))
    incoming_has_award = bool(PROGRAMME_CANDIDATE_TITLE_DEGREE_RE.search(incoming_clean))
    if incoming_has_award and not existing_has_award:
        return incoming_clean
    if existing_has_award and not incoming_has_award:
        return existing_clean

    if is_polluted_course_title(existing_clean) and not is_polluted_course_title(incoming_clean):
        return incoming_clean
    if is_polluted_course_title(incoming_clean) and not is_polluted_course_title(existing_clean):
        return existing_clean

    if abs(len(incoming_clean) - len(existing_clean)) >= 8:
        return incoming_clean if len(incoming_clean) < len(existing_clean) else existing_clean

    return existing_clean


def resolve_candidate_redirect_url(url: str) -> tuple[str, str, list[str]]:
    """
    Resolve common redirect wrapper URLs into the real destination URL.

    Returns:
        resolved_url, url_kind, flags

    This is intentionally universal and does not contain domain-specific logic.
    """
    from urllib.parse import parse_qs, unquote, urlparse

    flags: list[str] = []

    if not url:
        return "", "api_record_no_url", ["missing_url"]

    raw = str(url).strip()
    parsed = urlparse(raw)
    query = parse_qs(parsed.query)

    redirect_param_names = [
        "url",
        "u",
        "target",
        "targetUrl",
        "destination",
        "dest",
        "redirect",
        "redirectUrl",
        "returnUrl",
        "return",
        "next",
    ]

    lower_query = {str(k).lower(): v for k, v in query.items()}

    for key in redirect_param_names:
        values = query.get(key) or lower_query.get(key.lower())
        if not values:
            continue

        candidate = values[0]
        if not candidate:
            continue

        decoded = unquote(candidate).strip()

        if decoded.startswith("http://") or decoded.startswith("https://") or decoded.startswith("/"):
            flags.append(f"resolved_redirect_param={key}")
            return decoded, "redirect_wrapper", flags

    lower = raw.lower()
    if "redirect" in lower or "/s/redirect" in lower or "/redirect/" in lower:
        flags.append("redirect_like_url_without_resolved_target")
        return raw, "suspicious", flags

    return raw, "direct", flags


def candidate_dedupe_url_key(candidate: CrawlProgrammeCandidate) -> str:
    """
    Deduplication URL key that prefers resolvedUrl over original url.
    """
    best_url = candidate.resolvedUrl or ""
    if not best_url:
        try:
            resolved_url, _url_kind, _flags = resolve_candidate_redirect_url(candidate.url or "")
            best_url = resolved_url
        except Exception:
            best_url = ""

    if not best_url:
        best_url = candidate.url or ""

    base = candidate.sourceUrl or ""
    return normalise_candidate_url(best_url, base)


def programme_candidate_merge_priority(candidate: CrawlProgrammeCandidate) -> tuple:
    """
    Higher tuple wins during dedupe.
    """
    url = getattr(candidate, "resolvedUrl", "") or getattr(candidate, "url", "")
    flags = set(getattr(candidate, "qualityFlags", []) or [])
    raw = getattr(candidate, "raw", {}) or {}
    record_path = ""
    if isinstance(raw, dict):
        record_path = str(raw.get("recordPath", ""))

    url_kind = getattr(candidate, "urlKind", "") or ""
    if not url_kind and url:
        try:
            _resolved_url, inferred_kind, _flags = resolve_candidate_redirect_url(url)
            url_kind = inferred_kind
        except Exception:
            url_kind = ""

    return (
        1 if url else 0,
        1 if url_kind == "direct" else 0,
        1 if api_record_path_is_primary_search_result(record_path) else 0,
        0 if "missing_url" in flags else 1,
        int(getattr(candidate, "confidence", 0) or 0),
    )


def classify_candidate_url_quality(candidate: CrawlProgrammeCandidate) -> tuple[str, list[str], bool]:
    """
    Classify final candidate URL quality for Phase 2 readiness.

    Returns:
        url_kind, quality_flags, ready_for_phase2
    """
    flags: list[str] = []

    url = candidate.url or ""
    resolved_url, url_kind, redirect_flags = resolve_candidate_redirect_url(url)
    flags.extend(redirect_flags)

    check_url = resolved_url or url
    if not check_url:
        flags.append("missing_url")
    lower_url = (check_url or "").lower()
    candidate_name = candidate.name or ""
    lower_name = candidate_name.lower()

    candidate_kind = getattr(candidate, "candidateKind", "") or ""
    route_kind = getattr(candidate, "routeKind", "") or ""
    raw = getattr(candidate, "raw", {}) or {}
    parent_context_programme_bearing = bool(
        isinstance(raw, dict)
        and (
            raw.get("programmeContext")
            or raw.get("parentContextProgrammeBearing")
            or is_programme_listing_context(str(raw.get("parentContext") or ""))
        )
    )
    explicit_detail_reason = explicit_programme_detail_route_reason(lower_name, lower_url)
    opaque_detail_reason = opaque_cms_programme_detail_match_reason(
        candidate_name,
        lower_url,
        parent_context_programme_bearing=parent_context_programme_bearing,
    )
    opaque_programme_detail_exemption = bool(
        opaque_detail_reason
        and candidate_kind == "programme_detail"
        and route_kind == "course_detail"
    )

    if candidate_kind not in {"programme_detail", "programme_record_api"}:
        flags.append(f"unexpected_candidateKind={candidate_kind or 'missing'}")

    if route_kind in {
        "subject_page",
        "listing_page",
        "search_page",
        "faculty_school",
        "support_page",
        "news_page",
        "media_asset",
    }:
        flags.append(f"suspicious_routeKind={route_kind}")

    if re.search(r"/(study/)?subjects?(/|$)", lower_url):
        flags.append("subject_url_leak")

    if (
        is_search_or_listing_url(lower_url)
        or is_pagination_link_text(candidate_name)
        or is_generic_browse_or_category_label(candidate_name)
    ):
        flags.append("listing_url_leak")

    if (
        (SUPPORT_ENRICHMENT_ROUTE_RE.search(lower_url) or SUPPORT_ENRICHMENT_ROUTE_RE.search(lower_name))
        and not explicit_detail_reason
        and not opaque_programme_detail_exemption
    ):
        flags.append("support_url_leak")

    try:
        if PROGRAMME_CANDIDATE_MEDIA_REJECT_PATTERNS.search(lower_url):
            flags.append("media_url_leak")
    except NameError:
        pass

    if re.search(r"/news|/blog|/events|search/news|contenttypeid=news", lower_url):
        flags.append("news_url_leak")

    if re.search(r"/privacy|/terms|/cookies|/accessibility|/contact|/about|/staff|/alumni|/jobs|/careers", lower_url):
        flags.append("irrelevant_url_leak")

    has_direct_programme_url = False
    try:
        has_direct_programme_url = bool(
            PROGRAMME_DETAIL_ROUTE_RE.search(lower_url)
            or explicit_detail_reason
            or opaque_programme_detail_exemption
        )
    except NameError:
        has_direct_programme_url = bool(PROGRAMME_CANDIDATE_POSITIVE_URL_PATTERNS.search(lower_url))

    is_api_programme = candidate_kind == "programme_record_api"

    ready = False

    if has_direct_programme_url and not any(flag.endswith("_leak") for flag in flags):
        ready = True

    if is_api_programme and not any(flag in flags for flag in ["media_url_leak", "news_url_leak", "support_url_leak"]):
        if check_url:
            ready = True

    blocking_flags = {
        "missing_url",
        "api_record_no_url",
        "subject_url_leak",
        "support_url_leak",
        "media_url_leak",
        "news_url_leak",
        "irrelevant_url_leak",
        "redirect_like_url_without_resolved_target",
        "quality_check_failed",
        "non_award_short_course",
    }

    if url_kind in {"suspicious", "api_record_no_url"}:
        ready = False

    if any(flag in blocking_flags for flag in flags):
        ready = False

    if any(
        flag.endswith("_leak")
        or flag.startswith("unexpected_candidateKind")
        or flag.startswith("suspicious_routeKind")
        for flag in flags
    ):
        ready = False

    return url_kind, list(dict.fromkeys(flags))[:20], ready


def normalize_final_programme_candidates_for_phase2(
    candidates: list[CrawlProgrammeCandidate],
) -> tuple[list[CrawlProgrammeCandidate], CrawlProgrammeCandidateQualitySummary]:
    """
    Populate resolvedUrl/urlKind/qualityFlags and compute quality summary
    from the final merged programme candidates.

    This annotates candidates only; it does not filter or drop them.
    """
    from urllib.parse import urljoin

    summary = CrawlProgrammeCandidateQualitySummary(total=len(candidates))
    normalized: list[CrawlProgrammeCandidate] = []

    for cand in candidates:
        try:
            raw = getattr(cand, "raw", {}) or {}
            raw_text = str(raw.get("rawText") or "") if isinstance(raw, dict) else ""
            cand.name = clean_listing_metadata_from_candidate_name(
                cand.name or "",
                raw_text=raw_text,
                url=cand.url or "",
            )
            parent_context = str(raw.get("parentContext") or "") if isinstance(raw, dict) else ""
            cand.level = merge_candidate_level(
                explicit_level=cand.level or "",
                title=cand.name or "",
                candidate_url=cand.url or "",
                source_url=cand.sourceUrl or "",
                parent_context=parent_context,
                candidate_kind=cand.candidateKind or "",
                route_kind=cand.routeKind or "",
            )

            resolved_url, initial_kind, redirect_flags = resolve_candidate_redirect_url(cand.url or "")
            url_kind, quality_flags, ready = classify_candidate_url_quality(cand)

            if resolved_url:
                if resolved_url.startswith("/") and (cand.sourceUrl or cand.url):
                    cand.resolvedUrl = urljoin(cand.sourceUrl or cand.url, resolved_url)
                else:
                    cand.resolvedUrl = resolved_url
            else:
                cand.resolvedUrl = cand.url or ""

            cand.urlKind = url_kind or initial_kind or "unknown"
            merged_flags: list[str] = []
            for flag in list(cand.qualityFlags or []) + list(redirect_flags) + list(quality_flags):
                if flag and flag not in merged_flags:
                    merged_flags.append(flag)
            cand.qualityFlags = merged_flags[:20]

            source = (cand.source or "").lower()

            if source == "anchor":
                summary.fromAnchors += 1
            elif source == "api":
                summary.fromApis += 1
            elif source == "text_block":
                summary.fromTextBlocks += 1

            if cand.sourceUrl:
                summary.fromDiscoveredSources += 1

            if cand.candidateKind == "programme_detail":
                summary.directProgrammeUrls += 1

            if cand.candidateKind == "programme_record_api":
                summary.apiProgrammeRecords += 1

            if cand.urlKind == "redirect_wrapper":
                summary.redirectUrls += 1

            if cand.resolvedUrl and cand.resolvedUrl != cand.url:
                summary.resolvedUrls += 1

            if "subject_url_leak" in cand.qualityFlags:
                summary.subjectUrlLeaks += 1

            if "support_url_leak" in cand.qualityFlags:
                summary.supportUrlLeaks += 1

            if "media_url_leak" in cand.qualityFlags:
                summary.mediaUrlLeaks += 1

            if "news_url_leak" in cand.qualityFlags:
                summary.newsUrlLeaks += 1

            suspicious = (
                not ready
                or bool([
                    f for f in cand.qualityFlags
                    if f.endswith("_leak")
                    or f.startswith("unexpected_candidateKind")
                    or f.startswith("suspicious_routeKind")
                    or f in {
                        "missing_url",
                        "api_record_no_url",
                        "quality_check_failed",
                        "non_award_short_course",
                    }
                    or f == "redirect_like_url_without_resolved_target"
                ])
                or cand.urlKind == "api_record_no_url"
            )

            if suspicious:
                summary.suspiciousUrls += 1
                summary.needsReview += 1

                if len(summary.examplesNeedingReview) < 10:
                    summary.examplesNeedingReview.append({
                        "name": cand.name,
                        "url": cand.url,
                        "resolvedUrl": cand.resolvedUrl,
                        "candidateKind": cand.candidateKind,
                        "routeKind": cand.routeKind,
                        "source": cand.source,
                        "qualityFlags": cand.qualityFlags,
                    })
            else:
                summary.readyForPhase2 += 1

            normalized.append(cand)

        except Exception:
            cand.urlKind = cand.urlKind or "unknown"
            cand.qualityFlags = list(dict.fromkeys(list(cand.qualityFlags or []) + ["quality_check_failed"]))
            summary.suspiciousUrls += 1
            summary.needsReview += 1
            if len(summary.examplesNeedingReview) < 10:
                summary.examplesNeedingReview.append({
                    "name": cand.name,
                    "url": cand.url,
                    "resolvedUrl": cand.resolvedUrl,
                    "candidateKind": cand.candidateKind,
                    "routeKind": cand.routeKind,
                    "source": cand.source,
                    "qualityFlags": cand.qualityFlags,
                })
            normalized.append(cand)

    return normalized, summary


def candidate_is_from_discovered_source(candidate: CrawlProgrammeCandidate, seed_url: str) -> bool:
    """
    True if candidate came from a source page other than the original seed URL.
    """
    if not candidate.sourceUrl:
        return False

    try:
        return normalise_crawl_url(candidate.sourceUrl) != normalise_crawl_url(seed_url)
    except Exception:
        return False


def compute_programme_candidate_diagnostic_counts(
    candidates: list[CrawlProgrammeCandidate],
) -> dict[str, int]:
    """
    Compute final Phase 1 candidate counters for debug diagnostics.
    """
    url_keys: set[str] = set()
    name_keys: set[str] = set()
    academic_year_groups: dict[str, set[str]] = {}
    academic_year_candidate_counts: dict[str, int] = {}
    campus_variant_count = 0

    for cand in candidates:
        name = getattr(cand, "name", "") or ""
        url = getattr(cand, "resolvedUrl", "") or getattr(cand, "url", "") or ""
        base = getattr(cand, "sourceUrl", "") or ""

        name_key = normalise_candidate_name(name)
        if name_key:
            name_keys.add(name_key)

        url_key = normalise_candidate_url(url, base) if url else ""
        if url_key:
            url_keys.add(url_key)
            years = set(re.findall(r"/(20\d{2}-\d{2})(?=/|$)", url_key, flags=re.IGNORECASE))
            if years:
                variant_key = re.sub(r"/20\d{2}-\d{2}(?=/|$)", "/{academic-year}", url_key, flags=re.IGNORECASE)
                academic_year_groups.setdefault(variant_key, set()).update(years)
                academic_year_candidate_counts[variant_key] = academic_year_candidate_counts.get(variant_key, 0) + 1

        joined = f"{url} {name}".lower()
        if re.search(r"(/|\b)(dubai|malaysia|online|study)(/|\b)", joined):
            campus_variant_count += 1

    academic_year_variant_count = sum(
        academic_year_candidate_counts.get(group_key, 0)
        for group_key, years in academic_year_groups.items()
        if len(years) > 1
    )

    return {
        "uniqueProgrammeUrls": len(url_keys),
        "uniqueProgrammeNames": len(name_keys),
        "academicYearVariantCount": academic_year_variant_count,
        "campusVariantCount": campus_variant_count,
        "finalCandidateCount": len(candidates),
    }


def candidate_is_ready_for_detail_extraction(candidate: CrawlProgrammeCandidate) -> bool:
    """
    Return True if candidate is safe enough for Phase 2 detail-page rendering.
    """
    return is_depth_one_eligible(candidate).eligible


def count_healthy_seed_programme_candidates(
    candidates: list[CrawlProgrammeCandidate],
) -> int:
    return sum(
        1
        for candidate in candidates or []
        if (
            getattr(candidate, "candidateKind", "")
            in {"programme_detail", "programme_record_api"}
            and int(getattr(candidate, "confidence", 0) or 0)
            >= PROGRAMME_CANDIDATE_MIN_CONFIDENCE
            and not generic_non_programme_candidate_reason(
                getattr(candidate, "name", ""),
                getattr(candidate, "resolvedUrl", "")
                or getattr(candidate, "url", ""),
            )
        )
    )


def annotate_non_award_short_course_candidates(
    candidates: list[CrawlProgrammeCandidate],
    *,
    allow_non_award_short_courses: bool = False,
) -> int:
    rejected = 0
    if allow_non_award_short_courses:
        return rejected
    for candidate in candidates or []:
        is_short, reasons = classify_non_award_short_course(
            candidate.name or "",
            candidate.resolvedUrl or candidate.url or "",
        )
        if not is_short:
            continue
        rejected += 1
        flags = list(candidate.qualityFlags or [])
        if "non_award_short_course" not in flags:
            flags.append("non_award_short_course")
        candidate.qualityFlags = flags
        for reason in reasons:
            message = f"non-award short-course rejection: {reason}"
            if message not in candidate.reasons:
                candidate.reasons.append(message)
    return rejected


DEPTH_ONE_AWARD_RE = re.compile(
    r"\b(BA|BSc|BEng|MEng|BBA|LLB|MA|MSc|MBA|LLM|MRes|MPhil|PhD|DPhil|"
    r"Foundation Degree|FdA|FdSc|HND|HNC|Diploma|Certificate|"
    r"Postgraduate Certificate|Postgraduate Diploma)\b",
    re.IGNORECASE,
)
DEPTH_ONE_GENERIC_TITLE_RE = re.compile(
    r"^(online courses?|undergraduate courses?|postgraduate courses?|all courses?|courses?|"
    r"expert postgraduate courses?(?:\s+and\s+specialist postgraduate courses?)?|"
    r"specialist postgraduate courses?|short courses?|professional courses?|"
    r"course catalogue|course search|degree shows?(?:\s+20\d{2})?|exchange programme|study abroad|"
    r"course overview|live q&a|open days?|events?)$",
    re.IGNORECASE,
)
DEPTH_ONE_GENERIC_PATH_RE = re.compile(
    r"/(events?|news|blogs?|open-days?|degree-shows?|courses/(?:online|undergraduate|"
    r"postgraduate|search|expert-[^/?#]*courses|[^/?#]*courses)|"
    r"catalogue|course-search|campuses/exchange-programme|study-abroad|exchange-programme)"
    r"(?:/|$|\?)",
    re.IGNORECASE,
)
DEPTH_ONE_GENERIC_TEXT_RE = re.compile(
    r"\b(event|open day|live q&a|degree show|study abroad|exchange programme|"
    r"course search|all courses|online courses)\b",
    re.IGNORECASE,
)


def generic_non_programme_candidate_reason(title: str, url: str) -> str:
    """
    Reject event and broad category routes before they enter the detail queue.

    Award-bearing programme pages remain eligible when they use a genuinely
    specific programme route rather than an event/category landing route.
    """
    title_clean = " ".join(str(title or "").split()).strip()
    lower_title = title_clean.lower()
    try:
        path = (urlparse(str(url or "")).path or "").lower().rstrip("/")
    except Exception:
        path = str(url or "").lower().split("?", 1)[0].rstrip("/")

    if re.search(r"/(?:events?|open-days?|degree-shows?)(?:/|$)", path):
        return "event/open-day/degree-show route"
    if re.search(
        r"\b(live q\s*&?\s*a|degree shows?|course overview event|open days?|"
        r"event about|webinar|information session)\b",
        lower_title,
    ):
        return "event or live information-session title"

    category_paths = (
        "/courses/online",
        "/courses/undergraduate",
        "/courses/postgraduate",
        "/courses/search",
        "/course-search",
        "/catalogue",
    )
    if path in category_paths or re.search(
        r"/courses/(?:expert-[^/]*courses|specialist-[^/]*courses)$",
        path,
    ):
        return "generic course category/listing route"

    exchange_route = bool(re.search(
        r"/(?:study-abroad|exchange-programme|campuses/exchange-programme)(?:/|$)",
        path,
    ))
    if exchange_route and not (
        DEPTH_ONE_AWARD_RE.search(title_clean)
        and explicit_programme_detail_route_reason(title_clean, url)
    ):
        return "exchange/study-abroad page without a specific award-bearing programme"

    if is_generic_programme_title(title_clean):
        return "generic/category/non-programme title"
    return ""


def is_generic_programme_title(value: str) -> bool:
    title = " ".join(str(value or "").split()).strip()
    canonical = re.sub(r"\s+[|\-–—]\s+.*$", "", title).strip()
    return bool(
        not canonical
        or DEPTH_ONE_GENERIC_TITLE_RE.fullmatch(canonical)
    )


def _candidate_title_tokens(value: str) -> set[str]:
    ignored = {
        "the", "and", "with", "for", "from", "course", "programme", "program",
        "degree", "honours", "hons", "bachelor", "bachelors", "master", "masters",
        "undergraduate", "postgraduate", "online", "study", "of", "in", "at",
        "ba", "bsc", "beng", "meng", "bba", "llb", "ma", "msc", "mba", "llm",
        "mres", "mphil", "phd", "fda", "fdsc", "hnd", "hnc",
    }
    return {
        token
        for token in re.findall(r"[a-z0-9]+", str(value or "").lower())
        if len(token) >= 3 and token not in ignored
    }


def candidate_title_url_consistency(
    candidate: CrawlProgrammeCandidate,
) -> tuple[int, list[str], str]:
    title = candidate.name or ""
    url = candidate.resolvedUrl or candidate.url or ""
    lower_title = title.lower()
    lower_url = unquote(url).lower()
    title_tokens = _candidate_title_tokens(title)
    slug_tokens = set(slug_tokens_from_url(url))
    flags: list[str] = list(candidate.qualityFlags or [])
    reasons: list[str] = []
    score = 50

    bachelor_title = bool(re.search(r"\b(ba|bsc|beng|bba|llb|bachelor|undergraduate|foundation)\b", lower_title))
    master_title = bool(MASTERS_AWARD_EVIDENCE_RE.search(lower_title))
    bachelor_url = bool(re.search(r"/(undergraduate|bachelor)|[-_/](ba|bsc|beng|bba|llb)(?:[-_/]|$)", lower_url))
    master_url = bool(re.search(r"/(postgraduate|masters?)|[-_/](ma|msc|meng|mba|llm|mres)(?:[-_/]|$)", lower_url))

    if bachelor_title and master_url and not bachelor_url:
        score -= 45
        reasons.append("candidate title indicates undergraduate/bachelor level but URL indicates master/postgraduate")
    if master_title and bachelor_url and not master_url:
        score -= 45
        reasons.append("candidate title indicates master/postgraduate level but URL indicates undergraduate/bachelor")

    if title_tokens and slug_tokens:
        overlap = title_tokens & slug_tokens
        ratio = len(overlap) / max(1, min(len(title_tokens), len(slug_tokens)))
        if ratio >= 0.6:
            score += 30
            reasons.append("strong title/URL subject token overlap")
        elif ratio >= 0.3:
            score += 12
            reasons.append("partial title/URL subject token overlap")
        elif len(title_tokens) >= 2 and len(slug_tokens) >= 2:
            score -= 30
            reasons.append("candidate subject tokens are mostly absent from URL slug")

    if DEPTH_ONE_AWARD_RE.search(title):
        score += 10
    if is_generic_programme_title(title):
        score -= 60
        reasons.append("generic candidate title")

    score = max(0, min(100, score))
    if score < 45:
        flags.append("title_url_mismatch")
    return score, flags, "; ".join(reasons)


def is_depth_one_eligible(
    candidate: CrawlProgrammeCandidate,
    *,
    allow_non_award_short_courses: bool = False,
) -> DepthOneEligibilityResult:
    if not candidate:
        return DepthOneEligibilityResult(skipReason="missing candidate")

    title = " ".join(str(candidate.name or "").split()).strip()
    url = candidate.resolvedUrl or candidate.url or ""
    lower_blob = f"{title} {url}".lower()
    candidate_kind = candidate.candidateKind or ""
    route_kind = candidate.routeKind or ""
    quality_flags = list(candidate.qualityFlags or [])
    confidence = int(candidate.confidence or 0)
    score = confidence
    needs_review = False
    skip_reason = ""
    explicit_api = candidate_kind == "programme_record_api"
    award_title = bool(DEPTH_ONE_AWARD_RE.search(title))
    enrichment_page_type = classify_field_enrichment_page_type(title, url)
    non_award_short_course, short_course_reasons = (
        classify_non_award_short_course(title, url)
    )

    if (
        non_award_short_course
        and not allow_non_award_short_courses
    ):
        skip_reason = (
            "non-award short course: "
            + "; ".join(short_course_reasons or ["short-course signal"])
        )
        if "non_award_short_course" not in quality_flags:
            quality_flags.append("non_award_short_course")
    elif candidate_kind not in {"programme_detail", "programme_record_api"}:
        skip_reason = (
            f"candidate classification is {candidate_kind or 'unknown'}, "
            "not a programme detail/record"
        )
    elif route_kind and route_kind not in {"course_detail", "api_programme_record"}:
        skip_reason = f"route classification is {route_kind}, not a programme detail route"
    elif not url:
        skip_reason = "candidate has no detail URL"
    elif is_probable_homepage_url(url):
        skip_reason = "homepage/root URL"
    elif generic_non_programme_candidate_reason(title, url):
        skip_reason = generic_non_programme_candidate_reason(title, url)
    elif DEPTH_ONE_GENERIC_TEXT_RE.search(title) and not DEPTH_ONE_AWARD_RE.search(title):
        skip_reason = "event/category title without programme award signal"
    elif (
        enrichment_page_type
        in {
            "entry_requirements_page",
            "english_requirements_page",
            "fees_page",
            "funding_page",
            "general_admissions_page",
        }
        and not award_title
    ):
        skip_reason = f"field enrichment source classified as {enrichment_page_type}"

    blocking_flag_reasons = {
        "missing_url": "candidate has no detail URL",
        "api_record_no_url": "programme API record has no visitable URL",
        "subject_url_leak": "subject listing/source page",
        "listing_url_leak": "listing/search/category page",
        "support_url_leak": "support/fees/requirements page",
        "media_url_leak": "media/image/banner asset",
        "news_url_leak": "news/events/blog page",
        "irrelevant_url_leak": "irrelevant/legal/generic page",
        "redirect_like_url_without_resolved_target": "unresolved redirect wrapper",
        "quality_check_failed": "candidate quality check failed",
    }
    if not skip_reason:
        for flag in quality_flags:
            if flag in blocking_flag_reasons:
                skip_reason = blocking_flag_reasons[flag]
                break
            if str(flag).startswith("unexpected_candidateKind"):
                skip_reason = f"unexpected candidate kind flag: {flag}"
                break
            if str(flag).startswith("suspicious_routeKind"):
                skip_reason = f"suspicious route classification: {flag}"
                break

    detail_route = bool(
        explicit_programme_detail_route_reason(title, url)
        or (route_kind == "course_detail" and not is_search_or_listing_url(url))
    )
    subject_specific = len(_candidate_title_tokens(title)) >= 1 and not is_generic_programme_title(title)
    strong_positive = explicit_api or award_title or (detail_route and subject_specific)

    if not skip_reason and not strong_positive:
        skip_reason = "candidate lacks a strong individual programme signal"

    consistency_score, consistency_flags, consistency_reason = candidate_title_url_consistency(candidate)
    for flag in consistency_flags:
        if flag not in quality_flags:
            quality_flags.append(flag)
    if consistency_score < 45:
        needs_review = True
        score -= 30
    elif consistency_score < 60:
        needs_review = True
        score -= 10
    else:
        score += min(20, consistency_score - 50)

    if explicit_api:
        score += 35
    elif candidate.source == "anchor":
        score += 20
    elif candidate.source == "text_block":
        score -= 10
        needs_review = needs_review or not award_title
    if award_title:
        score += 25
    if not candidate.level:
        score -= 5
    if confidence < PROGRAMME_CANDIDATE_MIN_CONFIDENCE:
        skip_reason = (
            f"candidate confidence {confidence} is below "
            f"{PROGRAMME_CANDIDATE_MIN_CONFIDENCE}"
        )
    if "title_url_mismatch" in quality_flags:
        needs_review = True

    return DepthOneEligibilityResult(
        eligible=not bool(skip_reason),
        skipReason=skip_reason,
        qualityFlags=list(dict.fromkeys(quality_flags))[:30],
        needsReview=needs_review,
        eligibilityScore=max(0, min(200, score)),
        consistencyScore=consistency_score,
        consistencyReason=consistency_reason,
    )


def detail_candidate_skip_reason(candidate: CrawlProgrammeCandidate) -> str:
    """
    Explain why a candidate is not safe enough for depth-1 detail extraction.

    Selection remains downstream of the existing candidate classifier. This
    function only interprets its kind, route, confidence, and quality flags.
    """
    return is_depth_one_eligible(candidate).skipReason


def detail_candidate_priority(candidate: CrawlProgrammeCandidate) -> tuple[int, int, int, int]:
    candidate_kind = getattr(candidate, "candidateKind", "") or ""
    url_kind = getattr(candidate, "urlKind", "") or ""
    url = (
        getattr(candidate, "resolvedUrl", "")
        or getattr(candidate, "url", "")
        or ""
    ).lower()
    eligibility = is_depth_one_eligible(candidate)
    score = eligibility.eligibilityScore

    if candidate_kind == "programme_detail":
        score += 50
    if candidate_kind == "programme_record_api":
        score += 35
    if url_kind == "direct":
        score += 20
    if url_kind == "redirect_wrapper":
        score += 10
    if "/courses/" in url or "/course/" in url:
        score += 20
    if explicit_programme_detail_route_reason(candidate.name or "", url):
        score += 20

    raw = getattr(candidate, "raw", {}) or {}
    parent_context_programme_bearing = bool(
        isinstance(raw, dict)
        and (
            raw.get("programmeContext")
            or raw.get("parentContextProgrammeBearing")
            or is_programme_listing_context(str(raw.get("parentContext") or ""))
        )
    )
    if opaque_cms_programme_detail_match_reason(
        candidate.name or "",
        url,
        parent_context_programme_bearing=parent_context_programme_bearing,
    ):
        score += 20
    if "/programmes/" in url or "/programs/" in url:
        score += 15

    source_priority = {
        "api": 3,
        "anchor": 2,
        "text_block": 1,
    }.get((candidate.source or "").lower(), 0)
    return (
        0 if eligibility.needsReview else 1,
        source_priority,
        score,
        int(getattr(candidate, "confidence", 0) or 0),
    )


def infer_seed_intent(seed_url: str = "", seed_title: str = "") -> str:
    blob = f"{seed_url} {seed_title}".lower()
    if "undergraduate" in blob:
        return "undergraduate"
    if "postgraduate" in blob or "masters" in blob:
        return "postgraduate"
    if "online" in blob or "distance" in blob:
        return "online"
    return "broad"


def seed_level_preference(
    candidate: CrawlProgrammeCandidate,
    seed_intent: str,
) -> tuple[int, str]:
    blob = f"{candidate.name or ''} {candidate.level or ''} {candidate.url or ''}".lower()
    undergraduate = bool(re.search(
        r"\b(undergraduate|bachelor|foundation|ba|bsc|beng|bba|llb|fda|fdsc)\b",
        blob,
    ))
    postgraduate = bool(
        MASTERS_AWARD_EVIDENCE_RE.search(blob)
        or POSTGRADUATE_CERTIFICATE_RE.search(blob)
        or re.search(r"\b(phd|doctoral|doctorate)\b", blob)
    )
    online = bool(re.search(r"\b(online|distance)\b", blob))
    certificate = bool(re.search(r"\b(certificate|pgche|short course|cpd)\b", blob))

    if seed_intent == "undergraduate":
        if undergraduate and not postgraduate:
            return 60, "preferred_by_seed_level"
        if postgraduate and not undergraduate:
            return -80, "downranked_by_seed_level"
    elif seed_intent == "postgraduate":
        if postgraduate:
            return 60, "preferred_by_seed_level"
        if undergraduate:
            return -80, "downranked_by_seed_level"
    elif seed_intent == "online":
        return (40, "preferred_by_seed_level") if online else (0, "neutral_seed_level")
    elif seed_intent == "broad" and certificate:
        return -25, "downranked_niche_certificate_on_broad_seed"
    return 0, "neutral_seed_level"


def select_detail_candidates_for_phase2(
    candidates: list[CrawlProgrammeCandidate],
    max_detail_pages: Optional[int],
) -> list[CrawlProgrammeCandidate]:
    """
    Select ready programme candidates, optionally applying an explicit cap.
    """
    selected_tasks, _diagnostics = build_detail_extraction_tasks(
        candidates,
        max_detail_pages=max_detail_pages,
        extraction_mode="audit",
    )
    return [candidate for candidate, _task in selected_tasks]


async def render_programme_detail_page_for_markdown(
    context,
    url: str,
    warnings: list[str],
    expand_accordions: bool = True,
) -> tuple[str, int, int, list[str], dict]:
    """
    Render one programme detail page and return HTML.

    Returns:
        html, http_status, render_time_ms, page_warnings, render diagnostics
    """
    del warnings

    page_warnings: list[str] = []
    page = None
    render_context = context
    owns_render_context = False
    status_code = 0
    start = time.time()
    expansion_diagnostics = {
        "accordionsFound": 0,
        "accordionsExpanded": 0,
        "tabsFound": 0,
        "tabsExpanded": 0,
        "modalsAttempted": 0,
        "modalsExpanded": 0,
        "expansionErrors": [],
    }
    expansion_elapsed_ms = 0

    try:
        try:
            browser = getattr(context, "browser", None)
            if callable(browser):
                browser = browser()
            if browser is not None:
                render_context = await browser.new_context(
                    user_agent=USER_AGENT,
                    viewport={"width": 1280, "height": 900},
                    java_script_enabled=True,
                )
                owns_render_context = True
        except Exception as exc:
            page_warnings.append(
                "Could not create isolated detail context; using supplied "
                f"context: {str(exc)[:120]}"
            )
            render_context = context
            owns_render_context = False

        page = await render_context.new_page()

        await page.route(
            "**/*.{png,jpg,jpeg,gif,webp,svg,woff,woff2,ttf,otf,mp4,mp3}",
            lambda route: route.abort(),
        )

        response = await page.goto(
            url,
            timeout=NAVIGATION_TIMEOUT_MS,
            wait_until="domcontentloaded",
        )

        if response:
            try:
                status_code = response.status
            except Exception:
                status_code = 0

        try:
            await page.wait_for_load_state(
                "networkidle",
                timeout=NETWORK_IDLE_TIMEOUT_MS,
            )
        except PlaywrightTimeoutError:
            page_warnings.append("networkidle timed out on detail page; continuing.")

        try:
            await dismiss_cookie_banners(page)
        except Exception as e:
            page_warnings.append(f"Cookie dismissal skipped/failed: {str(e)[:100]}")

        try:
            await auto_scroll(page, max_scrolls=10, delay_ms=POST_SCROLL_WAIT_MS)
        except Exception as e:
            page_warnings.append(f"Auto-scroll skipped/failed: {str(e)[:100]}")

        if expand_accordions:
            expansion_started = time.monotonic()
            try:
                try:
                    expansion_diagnostics = await expand_details_and_tabs(
                        page,
                        max_clicks=20,
                        warnings=page_warnings,
                        preserve_url=True,
                        include_modals=True,
                    )
                except TypeError:
                    expansion_diagnostics = await expand_details_and_tabs(
                        page,
                        max_clicks=20,
                        warnings=page_warnings,
                    )
            except NameError:
                pass
            except Exception as e:
                message = f"Accordion/tab expansion skipped/failed: {str(e)[:100]}"
                page_warnings.append(message)
                expansion_diagnostics["expansionErrors"].append(message)
            expansion_elapsed_ms = int((time.monotonic() - expansion_started) * 1000)

        try:
            await asyncio.sleep(POST_LOAD_WAIT_MS / 1000)
        except Exception:
            pass

        html = ""
        for selector in ["main", "[role='main']", "article"]:
            try:
                locator = page.locator(selector).first
                if await locator.count():
                    candidate_html = await locator.inner_html(timeout=2500)
                    if candidate_html and len(candidate_html) >= 1200:
                        html = f"<main>{candidate_html}</main>"
                        page_warnings.append(
                            f"Used rendered primary content region ({selector}) for detail extraction."
                        )
                        break
            except Exception:
                continue

        if not html:
            html = await page.content()
            page_warnings.append(
                "No sufficiently rich primary content region was found; used full rendered HTML."
            )
        render_ms = int((time.time() - start) * 1000)
        page_title = ""
        try:
            page_title = " ".join(
                (await page.locator("h1").first.inner_text(timeout=1500)).split()
            ).strip()
        except Exception:
            try:
                page_title = " ".join((await page.title()).split()).strip()
            except Exception:
                page_title = ""

        links = []
        try:
            links = await page.eval_on_selector_all(
                "a[href]",
                """
                els => els.map(a => ({
                    text: (a.innerText || a.textContent || a.getAttribute('aria-label') || '')
                        .replace(/\\s+/g, ' ').trim().slice(0, 250),
                    href: a.href || ''
                })).filter(x => x.href)
                """
            )
        except Exception:
            links = []

        return html, status_code, render_ms, page_warnings, {
            **expansion_diagnostics,
            "accordionExpansionElapsedMs": expansion_elapsed_ms,
            "pageTitle": page_title,
            "links": links[:500],
            "sourceUsed": "rendered",
        }

    finally:
        if page:
            try:
                await page.close()
            except Exception:
                pass
        if owns_render_context and render_context:
            try:
                await render_context.close()
            except Exception:
                pass


async def extract_single_programme_from_detail_markdown(
    markdown: str,
    url: str,
    candidate: CrawlProgrammeCandidate,
    request: CrawlRequest,
    warnings: list[str],
    timing_diagnostics: Optional[dict] = None,
) -> tuple[list[ExtractedProgram], str, list[str]]:
    """
    Extract one programme record from a programme detail page markdown.
    """
    del request, warnings

    extraction_warnings: list[str] = []

    if not markdown or len(markdown) < 100:
        extraction_warnings.append("Detail markdown too short for reliable extraction.")
        return [], "", extraction_warnings

    candidate_name = candidate.name or ""
    candidate_url = candidate.resolvedUrl or candidate.url or url

    detail_instruction = f"""
You are extracting structured programme data from ONE programme detail page.

Important:
- This markdown should represent a single programme page.
- Extract only the main programme represented by this page.
- For description, extract the preserved programme overview verbatim. Do not
  summarize, paraphrase, rewrite, shorten, or merge it with other sections.
- Do not invent data.
- If a field is not present, use an empty string, empty list, or null according to the existing schema.
- Prefer international applicant information where available.
- Prefer Year 1 / standard entry requirements over foundation/pathway requirements when both appear.
- Use the official page URL as sourceUrl if the schema supports it.
- Candidate name hint: {candidate_name}
- Candidate URL: {candidate_url}
"""

    try:
        page_type = detect_page_type(markdown, candidate_url)
    except Exception:
        page_type = "unknown"

    if getattr(candidate, "candidateKind", "") in {"programme_detail", "programme_record_api"}:
        page_type = "detail"

    programmes, model_used, model_warnings = await run_programme_model_extraction(
        markdown=markdown,
        source_url=candidate_url,
        instruction_prefix=detail_instruction,
        max_programmes=1,
        page_type=page_type,
        timing_diagnostics=timing_diagnostics,
    )
    extraction_warnings.extend(model_warnings or [])

    return programmes[:1], model_used, extraction_warnings


async def extract_single_catalog_row_from_detail_markdown(
    markdown: str,
    url: str,
    candidate: CrawlProgrammeCandidate,
    timing_diagnostics: Optional[dict] = None,
) -> tuple[list[CatalogCourseRow], str, list[str]]:
    """
    Extract at most one catalog row from one programme detail page.
    """
    if not markdown or len(markdown) < 100:
        return [], "", ["Detail markdown too short for reliable catalog extraction."]

    rows, model_used, diagnostics = await run_catalog_model_extraction(
        markdown=markdown,
        source_url=url,
        page_type="detail",
    )
    warnings = list(diagnostics.get("parserWarnings") or [])
    if timing_diagnostics is not None:
        timing_diagnostics.update({
            "modelCallElapsedMs": int(diagnostics.get("modelCallElapsedMs", 0)),
            "parseElapsedMs": int(diagnostics.get("parseElapsedMs", 0)),
        })

    if len(rows) > 1:
        candidate_url_key = normalise_candidate_url(
            candidate.resolvedUrl or candidate.url or url,
            candidate.sourceUrl or url,
        )
        candidate_name_key = normalise_candidate_name(candidate.name or "")

        def row_score(row: CatalogCourseRow) -> int:
            score = 0
            row_url_key = normalise_candidate_url(row.courseUrl or "", url)
            row_name_key = normalise_candidate_name(row.courseName or "")
            if candidate_url_key and row_url_key == candidate_url_key:
                score += 100
            if candidate_name_key and row_name_key == candidate_name_key:
                score += 80
            elif candidate_name_key and row_name_key and (
                candidate_name_key in row_name_key or row_name_key in candidate_name_key
            ):
                score += 40
            score += sum(
                1
                for value in [
                    row.duration,
                    row.fees,
                    row.location,
                    row.language,
                    row.modeOfStudy,
                    row.credits,
                ]
                if str(value or "").strip()
            )
            return score

        rows = [max(rows, key=row_score)]
        warnings.append(
            "Detail-page catalog model returned multiple rows; kept the best candidate match."
        )

    return rows[:1], model_used, warnings


def _model_to_dict(value) -> dict:
    if value is None:
        return {}
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if hasattr(value, "dict"):
        return value.dict()
    if isinstance(value, dict):
        return dict(value)
    return {}


def _is_weak_extracted_value(field_name: str, value: str) -> bool:
    text = " ".join(str(value or "").split()).strip()
    lower = text.lower()
    if lower in {"", "unknown", "n/a", "na", "none", "not listed", "not specified", "-"}:
        return True
    if field_name in {"name", "courseName"}:
        generic_names = {
            "course",
            "programme",
            "program",
            "view course",
            "view programme",
            "view program",
            "find out more",
            "learn more",
        }
        return lower in generic_names or len(text) < 5
    if field_name in {"level", "levelOfStudy"}:
        return lower in {"", "other", "unknown", "not specified"}
    if field_name in {"description", "entry_requirements_general", "entry_requirements_international"}:
        return len(text) < 30
    if field_name in {"fees", "duration", "location", "language", "modeOfStudy"}:
        return len(text) < 2
    return False


def merge_audit_programme(
    base: ExtractedProgram,
    detail: Optional[ExtractedProgram],
    *,
    source_url: str = "",
) -> ExtractedProgram:
    """
    Keep listing/candidate data as the base and fill weak fields from detail data.
    """
    base_data = _model_to_dict(base)
    detail_data = _model_to_dict(detail)
    merged = dict(base_data)

    for field_name in ExtractedProgram.model_fields:
        existing = str(merged.get(field_name) or "")
        richer = str(detail_data.get(field_name) or "")
        if not richer:
            continue
        if _is_weak_extracted_value(field_name, existing):
            merged[field_name] = richer

    if source_url:
        merged["url"] = str(base_data.get("url") or source_url)

    normalized_level = normalise_level(
        " ".join([
            str(merged.get("level") or ""),
            str(merged.get("name") or ""),
            str(merged.get("url") or ""),
        ])
    )
    if not normalized_level:
        normalized_level = normalise_level(str(merged.get("level") or ""))
    if normalized_level:
        merged["level"] = normalized_level

    return ExtractedProgram(**merged)


def catalog_row_from_candidate(candidate: CrawlProgrammeCandidate) -> CatalogCourseRow:
    source_url = candidate.resolvedUrl or candidate.url or ""
    raw = candidate.raw if isinstance(candidate.raw, dict) else {}

    def raw_value(*keys: str) -> str:
        for key in keys:
            value = raw.get(key)
            if isinstance(value, (str, int, float)) and str(value).strip():
                return str(value).strip()
        return ""

    candidate_level = str(candidate.level or "").strip()
    level_blob = f"{candidate_level} {candidate.name or ''}".lower()
    if re.search(r"\b(foundation|foundation degree|foundation year|fda|fdsc)\b", level_blob):
        normalized_level = "Foundation"
    elif re.search(r"\b(diploma|certificate|pgdip|pgcert|hnd|hnc)\b", level_blob):
        normalized_level = "Certificate / Diploma"
    else:
        normalized_level = normalize_catalog_level_of_study(
            candidate_level,
            candidate.name or "",
        )
    return CatalogCourseRow(
        courseName=candidate.name or "",
        universityName=raw_value(
            "universityName",
            "university",
            "institutionName",
            "providerName",
        ),
        courseUrl=source_url,
        levelOfStudy=normalized_level,
        duration=raw_value("duration", "courseDuration"),
        fees=clean_catalog_fee_values(
            raw_value("fees", "tuitionFees", "tuition")
        ),
        location=raw_value("location", "campus", "studyLocation"),
        language=raw_value(
            "language",
            "languageOfInstruction",
            "language_of_instruction",
        ),
        modeOfStudy=raw_value(
            "modeOfStudy",
            "studyMode",
            "mode",
            "deliveryMode",
        ),
    )


def extract_ucas_entry_requirement_from_text(value: str) -> str:
    patterns = [
        r"\b\d{2,3}\s*[-–]\s*\d{2,3}\s+(?:new\s+)?UCAS(?:\s+tariff)?\s+points?\b",
        r"\b\d{2,3}\s+(?:new\s+)?UCAS(?:\s+tariff)?\s+points?\b",
        r"\bUCAS(?:\s+tariff)?\s+(?:points?\s*)?[:\-]?\s*\d{2,3}(?:\s*[-–]\s*\d{2,3})?\b",
    ]
    for pattern in patterns:
        match = re.search(pattern, value or "", re.IGNORECASE)
        if match:
            return " ".join(match.group(0).split())
    return ""


def detail_title_should_replace_candidate(
    candidate: CrawlProgrammeCandidate,
    detail_title: str,
) -> bool:
    title = " ".join(str(detail_title or "").split()).strip()
    if is_generic_programme_title(title) or len(title) > 220:
        return False
    detail_candidate = CrawlProgrammeCandidate(
        name=title,
        url=candidate.resolvedUrl or candidate.url or "",
        resolvedUrl=candidate.resolvedUrl or candidate.url or "",
        confidence=candidate.confidence,
        candidateKind="programme_detail",
        routeKind="course_detail",
    )
    detail_score, _flags, _reason = candidate_title_url_consistency(detail_candidate)
    original_score, original_flags, _original_reason = candidate_title_url_consistency(candidate)
    candidate_title = " ".join(str(candidate.name or "").split()).strip()
    candidate_tokens = _candidate_title_tokens(candidate_title)
    detail_tokens = _candidate_title_tokens(title)
    detail_adds_award = bool(
        DEPTH_ONE_AWARD_RE.search(title)
        and not DEPTH_ONE_AWARD_RE.search(candidate_title)
    )
    detail_is_clearer_superset = bool(
        candidate_tokens
        and candidate_tokens.issubset(detail_tokens)
        and normalise_candidate_name(title) != normalise_candidate_name(candidate_title)
    )
    return (
        "title_url_mismatch" in original_flags
        or is_generic_programme_title(candidate.name or "")
        or detail_adds_award
        or detail_is_clearer_superset
        or detail_score >= original_score + 15
    )


def is_generic_detail_result(
    record,
    source_url: str = "",
    source_content: str = "",
    *,
    allow_non_award_short_courses: bool = False,
) -> bool:
    data = _model_to_dict(record)
    name = data.get("name") or data.get("courseName") or ""
    is_short_course, _reasons = classify_non_award_short_course(
        name,
        source_url,
        source_content,
    )
    if is_short_course and not allow_non_award_short_courses:
        return True
    if is_generic_programme_title(name):
        return True
    return bool(
        DEPTH_ONE_GENERIC_PATH_RE.search(source_url or "")
        and not DEPTH_ONE_AWARD_RE.search(name)
    )


def filter_generic_depth_one_records(
    records: list,
    *,
    allow_non_award_short_courses: bool = False,
) -> tuple[list, int]:
    kept = []
    rejected = 0
    for record in records or []:
        data = _model_to_dict(record)
        source_url = data.get("url") or data.get("courseUrl") or ""
        if is_generic_detail_result(
            record,
            source_url,
            allow_non_award_short_courses=allow_non_award_short_courses,
        ):
            rejected += 1
            continue
        kept.append(record)
    return kept, rejected


def audit_programme_from_candidate(candidate: CrawlProgrammeCandidate) -> ExtractedProgram:
    raw = candidate.raw if isinstance(candidate.raw, dict) else {}

    def raw_value(*keys: str) -> str:
        for key in keys:
            value = raw.get(key)
            if isinstance(value, (str, int, float)) and str(value).strip():
                return str(value).strip()
        return ""

    programme_name = candidate.name or ""
    programme_url = candidate.resolvedUrl or candidate.url or ""
    return ExtractedProgram(
        name=programme_name,
        url=programme_url,
        programName=programme_name,
        programmeName=programme_name,
        universityName=raw_value(
            "universityName",
            "university",
            "institutionName",
            "providerName",
        ),
        programUrl=programme_url,
        programmeUrl=programme_url,
        level=candidate.level or "",
        location=raw_value("location", "campus", "studyLocation"),
        mode=raw_value(
            "mode",
            "modeOfStudy",
            "studyMode",
            "deliveryMode",
        ),
        duration=raw_value("duration", "courseDuration"),
        language_of_instruction=raw_value(
            "language_of_instruction",
            "languageOfInstruction",
            "language",
        ),
        description=raw_value(
            "description",
            "summary",
            "overview",
            "listingDescription",
        ),
        fees=raw_value("fees", "tuitionFees", "tuition"),
        entryRequirements=raw_value(
            "entryRequirements",
            "entry_requirements",
            "entryRequirementsGeneral",
        ),
        englishRequirements=raw_value(
            "englishRequirements",
            "english_requirements",
        ),
    )


def synchronize_audit_row_compatibility(
    programmes: list[ExtractedProgram],
) -> list[ExtractedProgram]:
    """Populate stable audit aliases without inventing unavailable values."""
    for programme in programmes or []:
        programme.programName = programme.programName or programme.name
        programme.programmeName = (
            programme.programmeName or programme.name
        )
        programme.programUrl = programme.programUrl or programme.url
        programme.programmeUrl = programme.programmeUrl or programme.url
        if not programme.fees:
            programme.fees = next(
                (
                    value
                    for value in [
                        programme.fee_international,
                        programme.fee_domestic,
                        programme.fee_eu,
                        programme.fee_state,
                        programme.fee_out_of_state,
                    ]
                    if str(value or "").strip()
                ),
                "",
            )
        programme.entryRequirements = (
            programme.entryRequirements
            or programme.entry_requirements_general
            or programme.entry_requirements_international
        )
        if not programme.englishRequirements:
            english_values = [
                programme.entry_ielts,
                programme.entry_toefl,
                programme.entry_pte,
                programme.entry_duolingo,
                programme.entry_cambridge,
                programme.entry_other_english,
            ]
            programme.englishRequirements = "; ".join(
                str(value).strip()
                for value in english_values
                if str(value or "").strip()
            )
    return programmes


def build_normal_candidate_fallback_rows(
    *,
    candidates: list[CrawlProgrammeCandidate],
    extraction_mode: str,
    allow_non_award_short_courses: bool = False,
) -> tuple[list[ExtractedProgram], list[CatalogCourseRow]]:
    """Convert eligible discovered candidates into final-schema fallback rows."""
    eligible_candidates = [
        candidate
        for candidate in (candidates or [])
        if is_depth_one_eligible(
            candidate,
            allow_non_award_short_courses=allow_non_award_short_courses,
        ).eligible
    ]
    if extraction_mode == "catalog":
        rows = [
            catalog_row_from_candidate(candidate)
            for candidate in eligible_candidates
        ]
        return [], rows
    programmes = [
        audit_programme_from_candidate(candidate)
        for candidate in eligible_candidates
    ]
    return programmes, []


def finalize_normal_extraction_rows(
    *,
    extract_details: bool,
    extraction_mode: str,
    extracted_programmes: list[ExtractedProgram],
    extracted_catalog_rows: list[CatalogCourseRow],
    candidates: list[CrawlProgrammeCandidate],
    diagnostics: CrawlDiagnostics,
    warnings: list[str],
    allow_non_award_short_courses: bool = False,
) -> tuple[list[ExtractedProgram], list[CatalogCourseRow]]:
    """
    Preserve normal model rows, or create final-schema rows from candidates.

    Candidate fallback is intentionally limited to Depth-1-off requests.
    """
    model_row_count = len(
        extracted_catalog_rows
        if extraction_mode == "catalog"
        else extracted_programmes
    )
    diagnostics.normalExtractionReturnedRows = model_row_count
    diagnostics.candidateFallbackRowsCreated = 0
    diagnostics.normalExtractionSucceeded = model_row_count > 0

    if extract_details:
        return extracted_programmes, extracted_catalog_rows

    diagnostics.candidateDiscoveryOnly = False
    if model_row_count > 0:
        diagnostics.finalOutputSource = "seed_listing_model_extraction"
        diagnostics.baseRowsCreated = model_row_count
        diagnostics.finalRowsReturned = model_row_count
        diagnostics.rowPreservationStatus = "complete"
        return extracted_programmes, extracted_catalog_rows

    fallback_programmes, fallback_catalog_rows = (
        build_normal_candidate_fallback_rows(
            candidates=candidates,
            extraction_mode=extraction_mode,
            allow_non_award_short_courses=allow_non_award_short_courses,
        )
    )
    fallback_count = len(
        fallback_catalog_rows
        if extraction_mode == "catalog"
        else fallback_programmes
    )
    diagnostics.candidateFallbackRowsCreated = fallback_count
    diagnostics.baseRowsCreated = fallback_count
    diagnostics.finalRowsReturned = fallback_count

    if fallback_count > 0:
        diagnostics.finalOutputSource = "candidate_fallback_rows"
        diagnostics.rowPreservationStatus = "complete"
        warnings.append(
            "Normal listing extraction returned no rows, so UniScrape "
            "created fallback rows from discovered programme links."
        )
        return fallback_programmes, fallback_catalog_rows

    if diagnostics.finalOutputSource != "seed_listing_model_extraction_failed":
        diagnostics.finalOutputSource = "seed_listing_model_extraction_empty"
    diagnostics.rowPreservationStatus = "not_requested"
    warnings.append(
        "Normal listing extraction returned no rows and no eligible "
        "programme candidates were available for fallback rows."
    )
    return extracted_programmes, extracted_catalog_rows


def build_extract_response_candidates(
    render_data: RenderResponse,
    seed_url: str,
) -> list[CrawlProgrammeCandidate]:
    """Build terminal-fallback candidates from the data already rendered by /extract."""
    candidate_links: list[dict] = []
    for link in list(render_data.programLinks or []) + list(render_data.links or []):
        candidate_links.append({
            "text": link.text or link.title or "",
            "href": link.href or "",
            "title": link.title or "",
            "score": 100,
            "programmeContext": True,
        })
    for card in render_data.programCards or []:
        candidate_links.append({
            "text": card.title or card.text or "",
            "href": card.url or "",
            "title": card.title or "",
            "score": 100,
            "programmeContext": True,
        })

    candidates = build_anchor_programme_candidates(
        candidate_links,
        seed_url,
    )
    for api in render_data.capturedApis or []:
        for program in api.programs or []:
            raw = program.extra if isinstance(program.extra, dict) else {}
            confidence, reasons, candidate_kind, route_kind = (
                score_programme_candidate(
                    name=program.name or "",
                    url=program.url or "",
                    source="api",
                    raw=raw,
                )
            )
            if (
                candidate_kind
                not in {"programme_detail", "programme_record_api"}
                or confidence < PROGRAMME_CANDIDATE_MIN_CONFIDENCE
            ):
                continue
            candidates.append(CrawlProgrammeCandidate(
                name=program.name or "",
                url=program.url or "",
                level=program.level or "",
                source="api",
                sourceUrl=api.endpointUrl or seed_url,
                confidence=confidence,
                reasons=reasons,
                raw=raw,
                candidateKind=candidate_kind,
                routeKind=route_kind,
            ))

    candidates, _removed = deduplicate_programme_candidates(candidates)
    candidates, _quality = normalize_final_programme_candidates_for_phase2(
        candidates
    )
    apply_candidate_frontend_semantics(candidates, [])
    return candidates


def apply_terminal_candidate_fallback(
    *,
    extract_details: bool,
    extraction_mode: str,
    extracted_programmes: list[ExtractedProgram],
    extracted_catalog_rows: list[CatalogCourseRow],
    candidates: list[CrawlProgrammeCandidate],
    warnings: list[str],
    normal_extraction_returned_rows: int,
    candidate_fallback_rows_created: int = 0,
    allow_non_award_short_courses: bool = False,
) -> tuple[
    list[ExtractedProgram],
    list[CatalogCourseRow],
    dict,
]:
    """Last-line guard ensuring Depth-1-off responses are never candidate-only."""
    current_rows = (
        extracted_catalog_rows
        if extraction_mode == "catalog"
        else extracted_programmes
    )
    terminal_info = {
        "normalExtractionAttempted": True,
        "normalExtractionReturnedRows": max(
            0,
            int(normal_extraction_returned_rows or 0),
        ),
        "candidateFallbackRowsCreated": max(
            0,
            int(candidate_fallback_rows_created or 0),
        ),
        "candidateDiscoveryOnly": False,
        "finalOutputSource": (
            "seed_listing_model_extraction"
            if normal_extraction_returned_rows
            else ""
        ),
    }
    if extract_details:
        terminal_info["finalOutputSource"] = "seed_listing_plus_depth_one"
        return extracted_programmes, extracted_catalog_rows, terminal_info

    if current_rows:
        if terminal_info["candidateFallbackRowsCreated"] > 0:
            terminal_info[
                "finalOutputSource"
            ] = "terminal_candidate_fallback_rows"
        return extracted_programmes, extracted_catalog_rows, terminal_info

    fallback_programmes, fallback_catalog_rows = (
        build_normal_candidate_fallback_rows(
            candidates=candidates,
            extraction_mode=extraction_mode,
            allow_non_award_short_courses=allow_non_award_short_courses,
        )
    )
    fallback_count = len(
        fallback_catalog_rows
        if extraction_mode == "catalog"
        else fallback_programmes
    )
    terminal_info["candidateFallbackRowsCreated"] = fallback_count
    if fallback_count > 0:
        terminal_info[
            "finalOutputSource"
        ] = "terminal_candidate_fallback_rows"
        warning = (
            "Normal listing extraction returned no rows, so UniScrape "
            "created fallback rows from discovered programme links."
        )
        if warning not in warnings:
            warnings.append(warning)
        return fallback_programmes, fallback_catalog_rows, terminal_info

    terminal_info[
        "finalOutputSource"
    ] = "seed_listing_model_extraction_empty"
    warning = (
        "Normal listing extraction returned no rows and no eligible "
        "programme candidates were available for fallback rows."
    )
    if warning not in warnings:
        warnings.append(warning)
    return extracted_programmes, extracted_catalog_rows, terminal_info


def finalize_extraction_response(
    *,
    route_name: str,
    handler_name: str,
    request_url: str,
    canonical_seed_url: str,
    extraction_mode: str,
    extract_details_requested: bool,
    debug_requested: bool,
    partial: bool,
    extracted_programmes: Optional[list[ExtractedProgram]],
    extracted_catalog_rows: Optional[list[CatalogCourseRow]],
    candidates: Optional[list[CrawlProgrammeCandidate]],
    warnings: list[str],
    started_at: datetime,
    started_monotonic: float,
    normal_extraction_attempted: bool,
    normal_rows_before_parsing: int = 0,
    normal_rows_after_parsing: int = 0,
    candidate_discovery_attempted: Optional[bool] = None,
    candidate_count: Optional[int] = None,
    final_candidate_count: Optional[int] = None,
    candidate_fallback_rows_created: int = 0,
    allow_non_award_short_courses: bool = False,
    apply_terminal_fallback: bool = True,
    base_rows_created: int = 0,
    detail_pages_planned: int = 0,
    detail_pages_attempted: int = 0,
    detail_pages_succeeded: int = 0,
    detail_rows_created: int = 0,
    base_fallback_rows_used: int = 0,
    final_output_source: str = "",
) -> tuple[
    list[ExtractedProgram],
    list[CatalogCourseRow],
    dict,
    dict,
]:
    """
    Final response boundary shared by /extract and /crawl.

    This is the only helper that applies the terminal candidate fallback,
    assigns mode-specific top-level row arrays, and calculates responseMeta
    and responseAudit from those assigned arrays.
    """
    mode = normalize_extraction_mode(extraction_mode)
    programmes = list(extracted_programmes or [])
    catalog_rows = list(extracted_catalog_rows or [])
    response_candidates = list(candidates or [])
    terminal_info = {
        "normalExtractionAttempted": bool(normal_extraction_attempted),
        "normalExtractionReturnedRows": max(
            0,
            int(normal_rows_after_parsing or 0),
        ),
        "candidateFallbackRowsCreated": max(
            0,
            int(candidate_fallback_rows_created or 0),
        ),
        "candidateDiscoveryOnly": False,
        "finalOutputSource": final_output_source,
    }

    if apply_terminal_fallback:
        programmes, catalog_rows, terminal_info = (
            apply_terminal_candidate_fallback(
                extract_details=bool(extract_details_requested),
                extraction_mode=mode,
                extracted_programmes=programmes,
                extracted_catalog_rows=catalog_rows,
                candidates=response_candidates,
                warnings=warnings,
                normal_extraction_returned_rows=(
                    normal_rows_after_parsing
                ),
                candidate_fallback_rows_created=(
                    candidate_fallback_rows_created
                ),
                allow_non_award_short_courses=(
                    allow_non_award_short_courses
                ),
            )
        )

    programmes = synchronize_audit_row_compatibility(programmes)
    final_catalog_rows = catalog_rows if mode == "catalog" else []
    final_programmes = programmes if mode == "audit" else []

    resolved_output_source = (
        final_output_source
        or terminal_info.get("finalOutputSource")
        or (
            "depth_one_detail_merge"
            if extract_details_requested
            else "seed_listing_model_extraction"
        )
    )
    terminal_info["finalOutputSource"] = resolved_output_source
    terminal_info["candidateDiscoveryOnly"] = False

    resolved_candidate_count = (
        max(0, int(candidate_count))
        if candidate_count is not None
        else len(response_candidates)
    )
    response_meta = build_extraction_response_meta(
        route_name=route_name,
        handler_name=handler_name,
        source_seed_url=request_url,
        canonical_seed_url=canonical_seed_url,
        extraction_mode=mode,
        extract_details_requested=bool(extract_details_requested),
        debug_requested=bool(debug_requested),
        partial=bool(partial),
        catalog_rows=final_catalog_rows,
        programmes=final_programmes,
        candidate_count=resolved_candidate_count,
        started_at=started_at,
        started_monotonic=started_monotonic,
    )
    response_audit = build_response_contract_audit(
        route_name=route_name,
        request_url=request_url,
        extraction_mode=mode,
        debug_requested=bool(debug_requested),
        extract_details_requested=bool(extract_details_requested),
        catalog_rows=final_catalog_rows,
        programmes=final_programmes,
        programs=final_programmes,
        candidates=response_candidates,
        candidate_count=resolved_candidate_count,
        final_candidate_count=final_candidate_count,
        candidate_discovery_attempted=candidate_discovery_attempted,
        normal_extraction_attempted=normal_extraction_attempted,
        normal_rows_before_parsing=normal_rows_before_parsing,
        normal_rows_after_parsing=normal_rows_after_parsing,
        candidate_fallback_attempted=bool(
            not extract_details_requested
            and normal_rows_after_parsing <= 0
        ),
        candidate_fallback_rows_created=terminal_info[
            "candidateFallbackRowsCreated"
        ],
        base_rows_created=max(
            int(base_rows_created or 0),
            (
                len(final_catalog_rows)
                if mode == "catalog"
                else len(final_programmes)
            )
            if not extract_details_requested
            else 0,
        ),
        detail_pages_planned=detail_pages_planned,
        detail_pages_attempted=detail_pages_attempted,
        detail_pages_succeeded=detail_pages_succeeded,
        detail_rows_created=detail_rows_created,
        merged_rows_created=(
            len(final_catalog_rows)
            if mode == "catalog"
            else len(final_programmes)
        ),
        base_fallback_rows_used=base_fallback_rows_used,
        final_output_source=resolved_output_source,
    )

    actual_row_count = (
        len(final_catalog_rows)
        if mode == "catalog"
        else len(final_programmes)
    )
    if response_meta.rowCount != actual_row_count:
        raise RuntimeError(
            "Response contract violation: responseMeta.rowCount does not "
            "match the final renderable row array."
        )

    response_fields = {
        "extractionMode": mode,
        "catalogRows": final_catalog_rows,
        "catalogRowCount": len(final_catalog_rows),
        "programmes": final_programmes,
        "programmeCount": len(final_programmes),
        "programs": final_programmes,
        "programCount": len(final_programmes),
        "partial": bool(partial),
        "finalOutputSource": resolved_output_source,
        "responseMeta": response_meta,
        "responseAudit": response_audit,
        "debugRowContract": response_audit,
    }
    return programmes, catalog_rows, response_fields, terminal_info


def merge_catalog_row(
    base: CatalogCourseRow,
    detail: Optional[CatalogCourseRow],
    *,
    source_url: str = "",
) -> CatalogCourseRow:
    """
    Fill weak listing values from detail data without replacing strong values.
    """
    base_data = _model_to_dict(base)
    detail_data = _model_to_dict(detail)
    merged = dict(base_data)

    for field_name in CatalogCourseRow.model_fields:
        if field_name == "courseUrl":
            continue
        existing = str(merged.get(field_name) or "")
        richer = str(detail_data.get(field_name) or "")
        if not richer:
            continue
        if _is_weak_extracted_value(field_name, existing):
            merged[field_name] = richer

    merged["courseUrl"] = str(base_data.get("courseUrl") or source_url or detail_data.get("courseUrl") or "")
    merged["levelOfStudy"] = normalize_catalog_level_of_study(
        str(merged.get("levelOfStudy") or ""),
        str(merged.get("courseName") or ""),
    )
    merged["fees"] = clean_catalog_fee_values(str(merged.get("fees") or ""))
    return CatalogCourseRow(**merged)


def merged_detail_field_names(base, merged) -> list[str]:
    base_data = _model_to_dict(base)
    merged_data = _model_to_dict(merged)
    return [
        field_name
        for field_name, value in merged_data.items()
        if str(value or "").strip()
        and str(value or "").strip() != str(base_data.get(field_name) or "").strip()
    ]


def _records_match(base, detail) -> bool:
    base_data = _model_to_dict(base)
    detail_data = _model_to_dict(detail)
    base_url = base_data.get("url") or base_data.get("courseUrl") or ""
    detail_url = detail_data.get("url") or detail_data.get("courseUrl") or ""
    if base_url and detail_url:
        try:
            if normalise_candidate_url(base_url, base_url) == normalise_candidate_url(detail_url, detail_url):
                return True
            base_path = _normalise_url_path(base_url).rstrip("/")
            detail_path = _normalise_url_path(detail_url).rstrip("/")
            if base_path and detail_path and base_path == detail_path:
                return True
        except Exception:
            pass
        # Two distinct programme URLs are distinct rows. Falling through to
        # substring title matching here collapsed titles such as "BA Fashion"
        # and "BA Fashion Management and Marketing".
        return False

    base_name = normalise_candidate_name(
        base_data.get("name") or base_data.get("courseName") or ""
    )
    detail_name = normalise_candidate_name(
        detail_data.get("name") or detail_data.get("courseName") or ""
    )
    return bool(
        base_name
        and detail_name
        and base_name == detail_name
    )


def merge_audit_programme_collections(
    base_programmes: list[ExtractedProgram],
    detail_programmes: list[ExtractedProgram],
) -> list[ExtractedProgram]:
    merged = list(base_programmes or [])
    for detail in detail_programmes or []:
        match_index = next(
            (index for index, base in enumerate(merged) if _records_match(base, detail)),
            None,
        )
        if match_index is None:
            merged.append(detail)
        else:
            merged[match_index] = merge_audit_programme(
                merged[match_index],
                detail,
                source_url=getattr(merged[match_index], "url", "") or getattr(detail, "url", ""),
            )
    return merged


def merge_catalog_row_collections(
    base_rows: list[CatalogCourseRow],
    detail_rows: list[CatalogCourseRow],
) -> list[CatalogCourseRow]:
    merged = list(base_rows or [])
    for detail in detail_rows or []:
        match_index = next(
            (index for index, base in enumerate(merged) if _records_match(base, detail)),
            None,
        )
        if match_index is None:
            merged.append(detail)
        else:
            merged[match_index] = merge_catalog_row(
                merged[match_index],
                detail,
                source_url=merged[match_index].courseUrl or detail.courseUrl,
            )
    return merged


def critical_detail_fields_missing(record, extraction_mode: str) -> list[str]:
    data = _model_to_dict(record)
    level_value = str(
        data.get("levelOfStudy")
        if extraction_mode == "catalog"
        else data.get("level")
        or ""
    )
    undergraduate = bool(
        re.search(r"\b(bachelor|undergraduate|foundation|other)\b", level_value, re.IGNORECASE)
    )
    if extraction_mode == "catalog":
        fields = [
            "fees",
            "credits",
            "duration",
            "location",
            "modeOfStudy",
        ]
        if undergraduate:
            fields.append("ucasEntryRequirements")
    else:
        fields = [
            "fee_international",
            "fee_domestic",
            "fee_eu",
            "entry_requirements_general",
            "entry_requirements_international",
            "entry_ielts",
            "entry_toefl",
            "entry_pte",
            "entry_duolingo",
            "entry_cambridge",
            "entry_other_english",
            "intake_dates",
            "application_deadline",
            "financial_aid",
            "scholarship",
            "scholarship_details",
            "accreditation",
        ]
        if undergraduate:
            fields.append("ucasEntryRequirements")
    return [
        field for field in fields
        if _is_weak_extracted_value(field, str(data.get(field) or ""))
    ]


def essential_fields_for_record(record, extraction_mode: str) -> list[str]:
    data = _model_to_dict(record)
    level = str(
        data.get("levelOfStudy")
        if extraction_mode == "catalog"
        else data.get("level")
        or ""
    )
    undergraduate = bool(
        re.search(r"\b(bachelor|undergraduate|foundation|other)\b", level, re.IGNORECASE)
    )
    if extraction_mode == "catalog":
        fields = [
            "courseName", "courseUrl", "levelOfStudy", "duration", "fees",
            "location", "modeOfStudy", "credits", "creditsUnit", "language",
        ]
    else:
        fields = [
            "name", "url", "level", "location", "mode", "duration",
            "description", "intake_dates", "fee_domestic", "fee_international",
            "fee_eu", "fee_per", "currency", "entry_requirements_general",
            "entry_requirements_international", "entry_ielts", "entry_toefl",
            "entry_pte", "entry_duolingo", "entry_cambridge", "scholarship",
            "financial_aid", "application_deadline",
        ]
    if undergraduate:
        fields.append("ucasEntryRequirements")
    return fields


def update_essential_field_diagnostics(
    diagnostic: CrawlDetailExtractionDiagnostic,
    record,
    extraction_mode: str,
    *,
    enrichment_attempted_fields: Optional[list[str]] = None,
):
    data = _model_to_dict(record)
    required = essential_fields_for_record(record, extraction_mode)
    found = [
        field for field in required
        if not _is_weak_extracted_value(field, str(data.get(field) or ""))
    ]
    missing = [field for field in required if field not in found]
    diagnostic.essentialFieldsRequired = required
    diagnostic.essentialFieldsFound = found
    diagnostic.essentialFieldsMissing = missing
    diagnostic.essentialFieldsAttemptedViaDetail = list(required)
    diagnostic.essentialFieldsAttemptedViaEnrichment = list(
        dict.fromkeys(enrichment_attempted_fields or [])
    )
    reason = diagnostic.fieldEnrichmentSkippedReason or "no matching scoped source value found"
    diagnostic.essentialFieldsUnresolvedReason = {
        field: reason for field in missing
    }


def build_detail_field_sources(record, source_url: str, extraction_mode: str) -> dict:
    data = _model_to_dict(record)
    fields = (
        list(CatalogCourseRow.model_fields)
        if extraction_mode == "catalog"
        else list(ExtractedProgram.model_fields)
    )
    return {
        field: {
            "sourceType": "programme_detail",
            "sourceUrl": source_url,
            "sourcePageType": "programme_detail",
            "matchedScope": {},
            "confidence": 5,
            "matchReason": "value extracted from programme detail page",
            "sourceTextSnippet": "",
        }
        for field in fields
        if str(data.get(field) or "").strip()
    }


def apply_scoped_enrichment_rules(
    record,
    rules: list[ScopedEnrichmentRule],
    context: dict,
    extraction_mode: str,
) -> tuple[object, dict, dict]:
    data = _model_to_dict(record)
    allowed_fields = (
        set(CatalogCourseRow.model_fields)
        if extraction_mode == "catalog"
        else set(ExtractedProgram.model_fields)
    )
    candidates_by_field: dict[str, list[tuple[int, ScopedEnrichmentRule, str]]] = {}
    rejected = 0
    ambiguous = 0

    for rule in rules or []:
        target_field = rule.fieldName
        if extraction_mode == "catalog":
            if target_field in {"fee_international", "fee_domestic", "fee_eu", "fees"}:
                target_field = "fees"
            elif target_field == "credits":
                target_field = "credits"
            elif target_field != "ucasEntryRequirements":
                continue
        elif target_field == "fees":
            fee_status = str((rule.scope or {}).get("feeStatus") or "").lower()
            if fee_status == "international":
                target_field = "fee_international"
            elif fee_status in {"home", "uk", "domestic", "local"}:
                target_field = "fee_domestic"
            elif fee_status == "eu":
                target_field = "fee_eu"
            else:
                rejected += 1
                ambiguous += 1
                continue

        if target_field not in allowed_fields:
            continue
        if not _is_weak_extracted_value(target_field, str(data.get(target_field) or "")):
            continue

        matched, score, reason = match_scoped_enrichment_rule(rule, context)
        if not matched:
            rejected += 1
            if "ambiguous" in reason or "needs review" in reason:
                ambiguous += 1
            continue
        candidates_by_field.setdefault(target_field, []).append((score, rule, reason))

    field_sources = {}
    filled = 0
    matched_count = 0
    for field_name, matches in candidates_by_field.items():
        matches.sort(key=lambda item: item[0], reverse=True)
        if extraction_mode == "catalog" and field_name == "fees":
            best_by_status: dict[str, tuple[int, ScopedEnrichmentRule, str]] = {}
            conflicting_statuses: set[str] = set()
            for match in matches:
                score, rule, reason = match
                status = str((rule.scope or {}).get("feeStatus") or "fee").lower()
                existing = best_by_status.get(status)
                if existing is None or score > existing[0]:
                    best_by_status[status] = match
                elif score == existing[0] and rule.value != existing[1].value:
                    conflicting_statuses.add(status)
            parts = []
            source_rules = []
            for status, match in best_by_status.items():
                if status in conflicting_statuses:
                    ambiguous += 1
                    rejected += 1
                    continue
                _score, rule, reason = match
                label = "" if status == "fee" else f"{status.title()}: "
                parts.append(f"{label}{rule.value}")
                source_rules.append((rule, reason))
            if parts:
                data["fees"] = " / ".join(parts)
                filled += 1
                matched_count += len(source_rules)
                first_rule, first_reason = source_rules[0]
                field_sources["fees"] = {
                    "sourceType": "field_enrichment",
                    "sourceUrl": first_rule.sourceUrl,
                    "sourcePageType": first_rule.sourcePageType,
                    "matchedScope": [rule.scope for rule, _reason in source_rules],
                    "confidence": max(rule.confidence for rule, _reason in source_rules),
                    "matchReason": "; ".join(reason for _rule, reason in source_rules),
                    "sourceTextSnippet": "\n".join(
                        rule.sourceTextSnippet for rule, _reason in source_rules
                    )[:1500],
                }
            continue

        best_score, best_rule, match_reason = matches[0]
        if len(matches) > 1 and matches[1][0] == best_score and matches[1][1].value != best_rule.value:
            ambiguous += 1
            rejected += len(matches)
            continue

        value = best_rule.value
        if extraction_mode == "catalog" and field_name == "fees":
            fee_status = str((best_rule.scope or {}).get("feeStatus") or "").strip()
            if fee_status:
                value = f"{fee_status.title()}: {value}"
        if extraction_mode == "catalog" and field_name == "credits":
            amount_match = re.search(r"\b(\d{1,3})\b", value)
            unit_match = re.search(
                r"\b(ECTS|UK credits?|US credits?|credit hours?)\b",
                value,
                re.IGNORECASE,
            )
            data["credits"] = amount_match.group(1) if amount_match else value
            if unit_match and _is_weak_extracted_value("creditsUnit", str(data.get("creditsUnit") or "")):
                data["creditsUnit"] = unit_match.group(1)
        elif extraction_mode == "audit" and field_name in {
            "fee_international",
            "fee_domestic",
            "fee_eu",
        }:
            amount_match = re.search(
                r"(?:£|€|\$|GBP|EUR|USD|AUD|CAD)\s?([\d,.]+(?:\s*[-–]\s*[\d,.]+)?)",
                value,
                re.IGNORECASE,
            )
            data[field_name] = amount_match.group(1) if amount_match else value
            if _is_weak_extracted_value("currency", str(data.get("currency") or "")):
                upper = value.upper()
                if "£" in value or "GBP" in upper:
                    data["currency"] = "GBP"
                elif "€" in value or "EUR" in upper:
                    data["currency"] = "EUR"
                elif "$" in value or "USD" in upper:
                    data["currency"] = "USD"
            if _is_weak_extracted_value("fee_per", str(data.get("fee_per") or "")):
                lower_value = value.lower()
                for period in ["per year", "per semester", "per term", "per credit", "total"]:
                    if period in lower_value:
                        data["fee_per"] = period
                        break
        else:
            data[field_name] = value

        matched_count += 1
        filled += 1
        field_sources[field_name] = {
            "sourceType": "cache" if "cache" in best_rule.matchReason.lower() else "field_enrichment",
            "sourceUrl": best_rule.sourceUrl,
            "sourcePageType": best_rule.sourcePageType,
            "matchedScope": best_rule.scope,
            "confidence": best_rule.confidence,
            "matchReason": match_reason,
            "sourceTextSnippet": best_rule.sourceTextSnippet,
        }

    if extraction_mode == "catalog":
        data["fees"] = clean_catalog_fee_values(str(data.get("fees") or ""))
    model = CatalogCourseRow(**data) if extraction_mode == "catalog" else ExtractedProgram(**data)
    return model, field_sources, {
        "rulesMatched": matched_count,
        "rulesRejected": rejected,
        "fieldsFilled": filled,
        "fieldsSkippedAmbiguous": ambiguous,
    }


def build_scoped_enrichment_system_prompt(
    target_context: Optional[dict],
    page_type: str,
    *,
    target_fields: Optional[list[str]] = None,
    programme_contexts: Optional[list[dict]] = None,
) -> str:
    contexts = programme_contexts or ([target_context] if target_context else [])
    return f"""You are extracting reusable scoped rules from one shared university page.

Return strict JSON only:
{{"rules":[{{"fieldName":"","value":"","scope":{{"programmeName":"","level":"","subject":"","campus":"","mode":"","feeStatus":"","academicYear":"","appliesUnlessOtherwiseStated":false}},"isUniversal":false,"confidence":0,"needsReview":false,"sourceTextSnippet":""}}]}}

Requested target fields: {json.dumps(target_fields or [], ensure_ascii=False)}
Programme contexts that may use this page: {json.dumps(contexts, ensure_ascii=False)}
Source page type: {page_type}

Rules:
- Extract all relevant fee, entry, English, international, UCAS, intake, deadline,
  scholarship/funding, accreditation, and credit rules requested by this batch.
- Do not guess, average, normalize, or invent fees or requirements.
- Do not use unrelated rows or collapse different rows into one generic rule.
- Preserve programme-specific rows separately.
- Preserve level-specific, fee-status, mode, campus, country, and academic-year rows separately.
- Do not cross undergraduate/postgraduate, subject, programme, campus, mode, or fee-status scopes.
- Home/UK fees never fill international fees and international fees never fill home/UK fees.
- Online values never apply to on-campus programmes unless explicitly shared.
- Preserve currencies, ranges, fee periods, academic years, and fee-status labels.
- Preserve IELTS, TOEFL, PTE, Duolingo, Cambridge, CAE, and CPE names and scores.
- UCAS points belong only in fieldName "ucasEntryRequirements"; never output "ucasTariff".
- UCAS points are not credits/ECTS.
- Use one rule per programme/table row where the source separates programmes.
- Set isUniversal=true only when the snippet explicitly applies to all programmes/students.
- Set appliesUnlessOtherwiseStated=true only when explicitly stated.
- If scope is ambiguous, set needsReview=true.
- Use empty strings for missing scope values.
"""


async def run_scoped_enrichment_model_extraction(
    snippets: list[dict],
    *,
    target_context: Optional[dict] = None,
    target_fields: Optional[list[str]] = None,
    programme_contexts: Optional[list[dict]] = None,
    source_url: str,
    page_type: str,
) -> tuple[list[ScopedEnrichmentRule], dict]:
    if not OPENROUTER_API_KEY or not snippets:
        return [], {"modelCallElapsedMs": 0, "parseElapsedMs": 0}

    content = "\n\n".join(
        f"SNIPPET {index + 1}\n{item.get('text', '')}"
        for index, item in enumerate(snippets)
    )
    system_prompt = build_scoped_enrichment_system_prompt(
        target_context,
        page_type,
        target_fields=target_fields,
        programme_contexts=programme_contexts,
    )
    model_started = time.monotonic()
    async with httpx.AsyncClient(timeout=120.0) as client:
        response = await client.post(
            OPENROUTER_URL,
            headers={
                "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                "HTTP-Referer": "https://www.uniscrape.com",
                "X-Title": "UniScrape",
                "Content-Type": "application/json",
            },
            json={
                "model": OPENROUTER_MODEL,
                "max_tokens": 5000,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": content},
                ],
            },
        )
        response.raise_for_status()
    model_ms = int((time.monotonic() - model_started) * 1000)

    parse_started = time.monotonic()
    raw_text = response.json()["choices"][0]["message"]["content"]
    payload = extract_json_payload_from_model_text(raw_text)
    raw_rules = payload.get("rules", []) if isinstance(payload, dict) else []
    rules = []
    for item in raw_rules:
        if not isinstance(item, dict):
            continue
        field_name = str(item.get("fieldName") or "")
        if field_name == "ucasTariff":
            field_name = "ucasEntryRequirements"
        if field_name not in {
            "fees", "fee_international", "fee_domestic", "fee_eu",
            "entry_requirements_general", "entry_requirements_international",
            "entry_ielts", "entry_toefl", "entry_pte", "entry_duolingo",
            "entry_cambridge", "ucasEntryRequirements", "credits",
            "intake_dates", "application_deadline", "financial_aid",
            "scholarship", "scholarship_details", "entry_other_english",
            "accreditation",
        }:
            continue
        value = " ".join(str(item.get("value") or "").split()).strip()
        if not value:
            continue
        rules.append(ScopedEnrichmentRule(
            fieldName=field_name,
            value=value,
            normalizedValue=value,
            sourceUrl=source_url,
            sourcePageType=page_type,
            sourceTextSnippet=str(item.get("sourceTextSnippet") or "")[:1500],
            confidence=max(0, min(5, int(item.get("confidence") or 0))),
            scope=item.get("scope") if isinstance(item.get("scope"), dict) else {},
            isUniversal=bool(item.get("isUniversal")),
            needsReview=bool(item.get("needsReview")),
        ))
    return rules, {
        "modelCallElapsedMs": model_ms,
        "parseElapsedMs": int((time.monotonic() - parse_started) * 1000),
    }


async def enrich_detail_record_with_scoped_pages(
    *,
    browser_context,
    record,
    candidate: CrawlProgrammeCandidate,
    detail_title: str,
    detail_links: list[dict],
    extraction_mode: str,
    request: CrawlRequest,
    runtime: Optional[CrawlRuntimeBudget],
    cache: dict,
    enrichment_state: dict,
    diagnostic: CrawlDetailExtractionDiagnostic,
    warnings: list[str],
):
    started = time.monotonic()
    diagnostic.fieldEnrichmentAttempted = True
    diagnostic.fieldSources = build_detail_field_sources(
        record,
        candidate.resolvedUrl or candidate.url or "",
        extraction_mode,
    )

    missing_fields = critical_detail_fields_missing(record, extraction_mode)
    if not missing_fields:
        diagnostic.fieldEnrichmentSkippedReason = "critical fields already populated"
        diagnostic.fieldEnrichmentElapsedMs = int((time.monotonic() - started) * 1000)
        return record
    all_enrichment_links = select_field_enrichment_links(
        detail_links,
        candidate.resolvedUrl or candidate.url or "",
        limit=max(20, int(request.max_field_enrichment_links_per_programme) * 5),
        target_fields=missing_fields,
    )
    diagnostic.fieldEnrichmentLinksFound = len(all_enrichment_links)
    selected_links = all_enrichment_links[
        :int(request.max_field_enrichment_links_per_programme)
    ]
    diagnostic.fieldEnrichmentLinksSelected = len(selected_links)
    diagnostic.fieldEnrichmentLinks = selected_links
    if not selected_links:
        diagnostic.fieldEnrichmentSkippedReason = "no relevant same-domain enrichment links"
        diagnostic.fieldEnrichmentElapsedMs = int((time.monotonic() - started) * 1000)
        return record

    programme_context = build_programme_scope_context(
        candidate_name=candidate.name or "",
        detail_name=detail_title,
        url=candidate.resolvedUrl or candidate.url or "",
        level=(
            getattr(record, "levelOfStudy", "")
            if extraction_mode == "catalog"
            else getattr(record, "level", "")
        ) or candidate.level,
        location=getattr(record, "location", ""),
        mode=(
            getattr(record, "modeOfStudy", "")
            if extraction_mode == "catalog"
            else getattr(record, "mode", "")
        ),
        broad_subject=getattr(record, "broad_subject", ""),
    )
    collected_rules: list[ScopedEnrichmentRule] = []

    for link in selected_links:
        page_url = str(link.get("url") or "")
        expected_type = str(link.get("pageType") or "support_enrichment")
        canonical = canonicalize_enrichment_url(page_url, expected_type)
        cache_key = canonical.canonicalUrlWithoutHash
        page_url = canonical.canonicalUrlWithoutHash
        cached = cache.get(cache_key) if request.use_scoped_enrichment_cache else None

        if cached:
            diagnostic.fieldEnrichmentPagesFromCache += 1
            page_entry = cached
        else:
            if int(enrichment_state.get("pagesFetched", 0)) >= int(request.max_total_field_enrichment_pages):
                diagnostic.fieldEnrichmentSkippedReason = "max_total_field_enrichment_pages cap reached"
                break
            try:
                render_result = await render_programme_detail_page_for_markdown(
                    context=browser_context,
                    url=page_url,
                    warnings=warnings,
                    expand_accordions=bool(request.expand_enrichment_accordions),
                )
                html, _status, _render_ms, page_warnings, render_meta = render_result
                diagnostic.warnings.extend(page_warnings or [])
                diagnostic.fieldEnrichmentPagesFetched += 1
                enrichment_state["pagesFetched"] = int(
                    enrichment_state.get("pagesFetched", 0)
                ) + 1

                text = detail_text_from_html(html, limit=0)
                rendered_classification = classify_enrichment_candidate(
                    text=str(render_meta.get("pageTitle", "")),
                    url=page_url,
                    page_text=text,
                )
                actual_type = str(
                    rendered_classification.get("enrichmentCandidateType")
                    or "reject"
                )
                if not rendered_classification.get("accepted"):
                    diagnostic.fieldEnrichmentPagesFailed += 1
                    continue
                snippets = split_enrichment_snippets(
                    text,
                    max_chars=int(request.max_field_enrichment_chars_per_page),
                )
                deterministic_rules = extract_scoped_rules_from_snippets(
                    snippets,
                    source_url=page_url,
                    source_page_type=actual_type,
                )
                page_entry = {
                    "url": page_url,
                    "pageType": actual_type,
                    "snippets": snippets,
                    "rules": deterministic_rules,
                    "renderDiagnostics": render_meta,
                    "modelRules": None,
                }
                if request.use_scoped_enrichment_cache:
                    cache[cache_key] = page_entry
            except Exception as exc:
                diagnostic.fieldEnrichmentPagesFailed += 1
                diagnostic.warnings.append(
                    f"Field enrichment page failed: {page_url}: {str(exc)[:160]}"
                )
                continue

        page_rules = list(page_entry.get("rules") or [])
        if cached:
            cached_rules = []
            for rule in page_rules:
                copied = rule.model_copy(deep=True)
                copied.matchReason = "reused from scoped enrichment cache"
                cached_rules.append(copied)
            page_rules = cached_rules
        relevant_snippets = select_relevant_enrichment_snippets(
            page_entry.get("snippets") or [],
            programme_context,
            page_entry.get("pageType") or expected_type,
            max_chars=int(request.max_field_enrichment_chars_per_page),
        )

        model_rules = page_entry.get("modelRules")
        if model_rules is None and not page_rules and relevant_snippets and OPENROUTER_API_KEY:
            try:
                model_rules, model_timing = await run_scoped_enrichment_model_extraction(
                    page_entry.get("snippets") or relevant_snippets,
                    target_fields=missing_fields,
                    programme_contexts=[programme_context],
                    source_url=page_url,
                    page_type=page_entry.get("pageType") or expected_type,
                )
                diagnostic.fieldEnrichmentModelElapsedMs += int(
                    model_timing.get("modelCallElapsedMs", 0)
                )
                page_entry["modelRules"] = model_rules
            except Exception as exc:
                diagnostic.warnings.append(
                    f"Scoped enrichment model extraction failed for {page_url}: {str(exc)[:160]}"
                )
                model_rules = []
        elif model_rules:
            for rule in model_rules:
                if "cache" not in rule.matchReason.lower():
                    rule.matchReason = "reused from scoped enrichment cache"

        collected_rules.extend(page_rules)
        collected_rules.extend(model_rules or [])

    diagnostic.fieldEnrichmentRulesExtracted = len(collected_rules)
    enriched, sources, merge_stats = apply_scoped_enrichment_rules(
        record,
        collected_rules,
        programme_context,
        extraction_mode,
    )
    diagnostic.fieldEnrichmentRulesMatched = int(merge_stats["rulesMatched"])
    diagnostic.fieldEnrichmentRulesRejected = int(merge_stats["rulesRejected"])
    diagnostic.fieldEnrichmentFieldsFilled = int(merge_stats["fieldsFilled"])
    diagnostic.fieldEnrichmentFieldsSkippedAmbiguous = int(
        merge_stats["fieldsSkippedAmbiguous"]
    )
    diagnostic.fieldSources.update(sources)
    if not sources and not diagnostic.fieldEnrichmentSkippedReason:
        diagnostic.fieldEnrichmentSkippedReason = "no scoped enrichment rule matched"
    diagnostic.fieldEnrichmentElapsedMs = int((time.monotonic() - started) * 1000)
    return enriched


async def execute_unique_enrichment_pages(
    *,
    browser_context,
    plan: dict,
    request: CrawlRequest,
    runtime: Optional[CrawlRuntimeBudget],
    warnings: list[str],
    cache: Optional[dict] = None,
) -> dict:
    """
    Render and parse every canonical enrichment page at most once per request.
    """
    started = time.monotonic()
    request_cache = cache if cache is not None else {}
    stats = {
        "pagesRendered": 0,
        "pagesFromCache": 0,
        "pagesParsed": 0,
        "pagesSkipped": 0,
        "skippedPages": [],
        "pagesFailed": 0,
        "pagesTimedOut": 0,
        "rulesExtracted": 0,
        "totalRenderElapsedMs": 0,
        "totalModelElapsedMs": 0,
        "totalElapsedMs": 0,
        "requestPacing": {},
    }
    enrichment_pacer = UniversalRequestPacer(
        enabled=bool(int(request.detail_delay_ms or 0) > 0),
        base_delay_ms=int(request.detail_delay_ms or 0),
        min_delay_ms=0,
        max_delay_ms=max(0, min(5000, int(request.detail_delay_ms or 0) * 3)),
    )

    pages = list((plan.get("pages") or {}).values())
    for page_index, page in enumerate(pages):
        cache_key = str(page.get("cacheKey") or "")
        cached = request_cache.get(cache_key)
        if cached:
            current_metadata = {
                key: list(page.get(key) or [])
                for key in [
                    "originalUrlsSeen",
                    "anchorsSeen",
                    "targetFieldsSeen",
                    "linkedByProgrammes",
                    "linkedProgrammeNames",
                    "pageTypeHints",
                ]
            }
            page.update(cached)
            for key, values in current_metadata.items():
                page[key] = list(dict.fromkeys(list(page.get(key) or []) + values))
            page["fromCache"] = True
            stats["pagesFromCache"] += 1
            if str(page.get("status") or "") in {
                "parsed_rules",
                "no_relevant_rules_for_requested_fields",
            }:
                stats["pagesParsed"] += 1
            continue

        if page_index >= int(request.max_total_field_enrichment_pages):
            page["status"] = "skipped_cap"
            page["error"] = "max_total_field_enrichment_pages cap reached"
            stats["pagesSkipped"] += 1
            stats["skippedPages"].append({
                "url": str(page.get("canonicalUrlWithoutHash") or ""),
                "reason": page["error"],
            })
            continue

        page_url = str(page.get("canonicalUrlWithoutHash") or "")
        page_type = str(page.get("sourcePageType") or "support_enrichment")
        render_started = time.monotonic()
        try:
            await enrichment_pacer.wait(page_url, phase="enrichment")
            render_coro = render_programme_detail_page_for_markdown(
                context=browser_context,
                url=page_url,
                warnings=warnings,
                expand_accordions=bool(request.expand_enrichment_accordions),
            )
            if runtime:
                render_result = await asyncio.wait_for(
                    render_coro,
                    timeout=runtime_stage_timeout_seconds(runtime, "detail"),
                )
            else:
                render_result = await render_coro
            if len(render_result) == 4:
                html, _status, render_ms, page_warnings = render_result
                render_meta = {}
            else:
                html, _status, render_ms, page_warnings, render_meta = render_result
            warnings.extend(page_warnings or [])
            if not html or len(html) < 20:
                raise RuntimeError("shared enrichment page rendered empty HTML")
            render_elapsed = max(
                int(render_ms or 0),
                int((time.monotonic() - render_started) * 1000),
            )
            page["timings"]["renderElapsedMs"] = render_elapsed
            page["timings"]["expansionElapsedMs"] = int(
                render_meta.get("accordionExpansionElapsedMs", 0) or 0
            )
            page["rendered"] = True
            page["expanded"] = bool(
                render_meta.get("accordionsExpanded")
                or render_meta.get("tabsExpanded")
                or render_meta.get("modalsExpanded")
            )
            stats["pagesRendered"] += 1
            stats["totalRenderElapsedMs"] += render_elapsed

            text = detail_text_from_html(html, limit=0)
            heading_samples = [
                match.group(1)
                for match in re.finditer(
                    r"^#{1,6}\s+(.+)$",
                    text,
                    re.MULTILINE,
                )
            ][:100]
            rendered_classification = classify_enrichment_candidate(
                text=str(render_meta.get("pageTitle", "")),
                url=page_url,
                page_text=text,
                headings=heading_samples,
                nearby_anchor_text=" ".join(
                    str(value)
                    for value in (page.get("linkedProgrammeNames") or [])
                ),
            )
            actual_type = str(
                rendered_classification.get("enrichmentCandidateType")
                or "reject"
            )
            page["enrichmentCandidateType"] = actual_type
            page["enrichmentConfidence"] = int(
                rendered_classification.get("enrichmentConfidence") or 0
            )
            page["enrichmentRejectReason"] = str(
                rendered_classification.get("enrichmentRejectReason") or ""
            )
            page["enrichmentSelectionReasons"] = list(
                rendered_classification.get("enrichmentSelectionReasons") or []
            )
            if not rendered_classification.get("accepted"):
                page["status"] = "rejected_after_render"
                page["error"] = (
                    page["enrichmentRejectReason"]
                    or "rendered page was not a supported enrichment source"
                )
                request_cache[cache_key] = dict(page)
                stats["pagesParsed"] += 1
                continue
            page["sourcePageType"] = actual_type

            compact_started = time.monotonic()
            snippets = split_enrichment_snippets(
                text,
                max_chars=int(request.max_field_enrichment_chars_per_page),
            )
            page["pageType"] = actual_type
            page["rawMarkdownChars"] = len(text)
            page["compactedMarkdownChars"] = sum(
                len(str(snippet.get("text") or "")) for snippet in snippets
            )
            page["compactionStrategy"] = "full_page_semantic_section_chunks"
            page["chunkCount"] = len(snippets)
            page["markdownCharsBeforeCompaction"] = len(text)
            page["markdownCharsAfterCompaction"] = page["compactedMarkdownChars"]
            page["timings"]["compactionElapsedMs"] = int(
                (time.monotonic() - compact_started) * 1000
            )

            deterministic_rules = extract_scoped_rules_from_snippets(
                snippets,
                source_url=page_url,
                source_page_type=actual_type,
            )
            model_rules: list[ScopedEnrichmentRule] = []
            model_parse_failed = False
            target_fields = list(page.get("targetFieldsSeen") or [])
            covered = {rule.fieldName for rule in deterministic_rules}
            if covered & {"fees", "fee_domestic", "fee_international", "fee_eu"}:
                covered.add("fees")
            should_model_parse = bool(
                OPENROUTER_API_KEY
                and snippets
                and (not deterministic_rules or bool(set(target_fields) - covered))
            )
            if should_model_parse:
                contexts = [
                    item.get("programmeContext") or {}
                    for item in plan.get("programmes") or []
                    if item.get("programmeKey") in set(page.get("linkedByProgrammes") or [])
                ]
                model_signal_re = re.compile(
                    r"(?:fees?|tuition|funding|scholarship|entry|admission|"
                    r"international|english|ielts|toefl|pte|duolingo|cambridge|"
                    r"ucas|intake|start date|application deadline|credits?|ects|"
                    r"£|€|\$|gbp|eur|usd)",
                    re.IGNORECASE,
                )
                model_snippets = [
                    snippet for snippet in snippets
                    if model_signal_re.search(
                        f"{snippet.get('title', '')}\n{snippet.get('text', '')}"
                    )
                ] or snippets
                model_batches: list[list[dict]] = []
                current_batch: list[dict] = []
                current_chars = 0
                model_chunk_limit = int(
                    request.max_field_enrichment_chars_per_page
                )
                for snippet in model_snippets:
                    snippet_chars = len(str(snippet.get("text") or ""))
                    if (
                        current_batch
                        and current_chars + snippet_chars > model_chunk_limit
                    ):
                        model_batches.append(current_batch)
                        current_batch = []
                        current_chars = 0
                    current_batch.append(snippet)
                    current_chars += snippet_chars
                if current_batch:
                    model_batches.append(current_batch)
                page["modelChunkCount"] = len(model_batches)

                model_errors: list[str] = []
                for model_batch in model_batches:
                    try:
                        model_coro = run_scoped_enrichment_model_extraction(
                            model_batch,
                            target_fields=target_fields,
                            programme_contexts=contexts,
                            source_url=page_url,
                            page_type=actual_type,
                        )
                        if runtime:
                            batch_rules, model_timing = await asyncio.wait_for(
                                model_coro,
                                timeout=runtime_stage_timeout_seconds(
                                    runtime,
                                    "detail",
                                ),
                            )
                        else:
                            batch_rules, model_timing = await model_coro
                        model_rules.extend(batch_rules)
                        model_elapsed = int(
                            model_timing.get("modelCallElapsedMs", 0) or 0
                        )
                        page["timings"]["modelElapsedMs"] = int(
                            page["timings"].get("modelElapsedMs", 0)
                        ) + model_elapsed
                        page["timings"]["parseElapsedMs"] = int(
                            page["timings"].get("parseElapsedMs", 0)
                        ) + int(model_timing.get("parseElapsedMs", 0) or 0)
                        stats["totalModelElapsedMs"] += model_elapsed
                    except Exception as exc:
                        model_errors.append(str(exc)[:300])
                if model_errors:
                    page["diagnostics"]["modelParseErrors"] = model_errors
                    model_parse_failed = len(model_rules) == 0

            rules = deterministic_rules + model_rules
            deduped_rules: list[ScopedEnrichmentRule] = []
            seen_rules: set[tuple[str, str, str]] = set()
            for rule in rules:
                key = (
                    rule.fieldName,
                    rule.normalizedValue or rule.value,
                    json.dumps(rule.scope or {}, sort_keys=True),
                )
                if key in seen_rules:
                    continue
                seen_rules.add(key)
                deduped_rules.append(rule)

            page["rules"] = deduped_rules
            page["rulesExtracted"] = len(deduped_rules)
            page["fieldNamesExtracted"] = sorted({
                rule.fieldName for rule in deduped_rules
            })
            relevant_rules = [
                rule for rule in deduped_rules
                if not target_fields or rule.fieldName in set(target_fields)
                or (
                    "fees" in target_fields
                    and rule.fieldName in {"fee_domestic", "fee_international", "fee_eu"}
                )
            ]
            page["usefulForFields"] = sorted({
                rule.fieldName for rule in relevant_rules
            })
            covered_requested_fields = set(page["usefulForFields"])
            if covered_requested_fields & {
                "fees", "fee_domestic", "fee_international", "fee_eu"
            }:
                covered_requested_fields.add("fees")
            page["notUsefulForFields"] = sorted(
                set(target_fields) - covered_requested_fields
            )
            if model_parse_failed and not deterministic_rules:
                page["status"] = "failed_parse"
                page["error"] = str(
                    page["diagnostics"].get("modelParseErrors")
                    or "model parse failed"
                )
                stats["pagesFailed"] += 1
            else:
                page["status"] = (
                    "parsed_rules"
                    if relevant_rules
                    else "no_relevant_rules_for_requested_fields"
                )
            if page["status"] in {
                "parsed_rules",
                "no_relevant_rules_for_requested_fields",
            }:
                stats["pagesParsed"] += 1
            stats["rulesExtracted"] += len(deduped_rules)
            if page["status"] in {
                "parsed_rules",
                "no_relevant_rules_for_requested_fields",
            }:
                request_cache[cache_key] = dict(page)
        except (asyncio.TimeoutError, PlaywrightTimeoutError):
            page["status"] = "timed_out"
            page["error"] = "shared enrichment render timed out"
            stats["pagesTimedOut"] += 1
        except Exception as exc:
            page["status"] = "failed_render"
            page["error"] = str(exc)[:500]
            page["diagnostics"]["renderCrash"] = bool(
                re.search(r"target crashed|page crashed|browser.*closed", str(exc), re.IGNORECASE)
            )
            stats["pagesFailed"] += 1

    stats["totalElapsedMs"] = int((time.monotonic() - started) * 1000)
    stats["requestPacing"] = enrichment_pacer.diagnostics()
    return stats


def apply_cross_programme_enrichment_plan(
    *,
    plan: dict,
    extraction_mode: str,
) -> tuple[list[dict], dict]:
    """
    Match page-level cached rules independently for every programme context.
    """
    started = time.monotonic()
    pages = plan.get("pages") or {}
    updated_items: list[dict] = []
    total_matched = 0
    total_filled = 0

    for item in plan.get("programmes") or []:
        diagnostic: CrawlDetailExtractionDiagnostic = item["diagnostic"]
        record = item["record"]
        page_rules: list[ScopedEnrichmentRule] = []
        pages_from_cache = 0
        pages_fetched = 0
        pages_failed = 0
        for page_key in item.get("pageKeys") or []:
            page = pages.get(page_key) or {}
            status = str(page.get("status") or "")
            if page.get("fromCache"):
                pages_from_cache += 1
            elif status in {"parsed_rules", "no_relevant_rules_for_requested_fields"}:
                if item.get("programmeKey") == page.get("primaryProgrammeKey"):
                    pages_fetched += 1
                else:
                    pages_from_cache += 1
            if status in {"failed_render", "failed_parse", "timed_out"}:
                pages_failed += 1
            if (page.get("diagnostics") or {}).get("renderCrash"):
                diagnostic.renderCrash = True
                diagnostic.renderCrashReason = str(page.get("error") or "")
            page_rules.extend(page.get("rules") or [])

        match_started = time.monotonic()
        enriched, sources, merge_stats = apply_scoped_enrichment_rules(
            record,
            page_rules,
            item.get("programmeContext") or {},
            extraction_mode,
        )
        match_elapsed = int((time.monotonic() - match_started) * 1000)
        total_matched += int(merge_stats["rulesMatched"])
        total_filled += int(merge_stats["fieldsFilled"])

        diagnostic.fieldEnrichmentAttempted = bool(item.get("targetFields"))
        diagnostic.fieldEnrichmentPlanned = bool(item.get("pageKeys"))
        diagnostic.missingCriticalFields = list(item.get("targetFields") or [])
        diagnostic.fieldEnrichmentTargetFields = list(item.get("targetFields") or [])
        diagnostic.fieldEnrichmentLinksFound = len(item.get("selectedLinks") or [])
        diagnostic.fieldEnrichmentLinksSelected = len(item.get("selectedLinks") or [])
        diagnostic.fieldEnrichmentLinks = list(item.get("selectedLinks") or [])
        diagnostic.fieldEnrichmentLinksSkippedBecauseFieldsAlreadyStrong = (
            len(item.get("links") or [])
            if not item.get("targetFields")
            else 0
        )
        diagnostic.fieldEnrichmentPagesFetched = pages_fetched
        diagnostic.fieldEnrichmentPagesFromCache = pages_from_cache
        diagnostic.fieldEnrichmentPagesFailed = pages_failed
        diagnostic.fieldEnrichmentRulesExtracted = len(page_rules)
        diagnostic.fieldEnrichmentRulesMatched = int(merge_stats["rulesMatched"])
        diagnostic.fieldEnrichmentRulesRejected = int(merge_stats["rulesRejected"])
        diagnostic.fieldEnrichmentFieldsFilled = int(merge_stats["fieldsFilled"])
        diagnostic.fieldEnrichmentFieldsSkippedAmbiguous = int(
            merge_stats["fieldsSkippedAmbiguous"]
        )
        diagnostic.fieldEnrichmentElapsedMs += match_elapsed
        diagnostic.fieldSources.update(sources)
        for field_name, source in sources.items():
            source_url = str(source.get("sourceUrl") or "")
            source_key = canonicalize_enrichment_url(
                source_url,
                str(source.get("sourcePageType") or ""),
            ).canonicalUrlWithoutHash
            source_page = pages.get(source_key)
            if not source_page:
                continue
            source_page.setdefault("programmesMatched", [])
            programme_name = str(item.get("programmeName") or "")
            if programme_name and programme_name not in source_page["programmesMatched"]:
                source_page["programmesMatched"].append(programme_name)
            source_page["fieldsFilled"] = int(
                source_page.get("fieldsFilled", 0)
            ) + 1
            source_page["rulesMatched"] = int(
                source_page.get("rulesMatched", 0)
            ) + 1
            source_page.setdefault("fieldsFilledNames", [])
            if field_name not in source_page["fieldsFilledNames"]:
                source_page["fieldsFilledNames"].append(field_name)
        if not item.get("targetFields"):
            diagnostic.fieldEnrichmentSkippedReason = "critical fields already populated"
        elif not item.get("pageKeys"):
            diagnostic.fieldEnrichmentSkippedReason = "no relevant same-domain enrichment links"
        elif not sources:
            statuses = {
                str((pages.get(key) or {}).get("status") or "")
                for key in item.get("pageKeys") or []
            }
            if "skipped_cap" in statuses:
                diagnostic.fieldEnrichmentSkippedReason = "shared enrichment page cap reached"
            elif "timed_out" in statuses:
                diagnostic.fieldEnrichmentSkippedReason = "shared enrichment page timed out"
            elif statuses & {"failed_render", "failed_parse"}:
                diagnostic.fieldEnrichmentSkippedReason = "shared enrichment page failed"
            elif "parsed_rules" in statuses:
                diagnostic.fieldEnrichmentSkippedReason = "rules exist but no programme scope matched"
            else:
                diagnostic.fieldEnrichmentSkippedReason = "no relevant rules for requested fields"
        update_essential_field_diagnostics(
            diagnostic,
            enriched,
            extraction_mode,
            enrichment_attempted_fields=list(item.get("targetFields") or []),
        )
        item["record"] = enriched
        updated_items.append(item)

    return updated_items, {
        "rulesMatched": total_matched,
        "fieldsFilled": total_filled,
        "ruleMatchElapsedMs": int((time.monotonic() - started) * 1000),
    }


def build_detail_extraction_tasks(
    candidates: list[CrawlProgrammeCandidate],
    *,
    max_detail_pages: Optional[int],
    extraction_mode: str,
    seed_url: str = "",
    seed_title: str = "",
    allow_non_award_short_courses: bool = False,
) -> tuple[list[tuple[CrawlProgrammeCandidate, CrawlDetailExtractionDiagnostic]], list[CrawlDetailExtractionDiagnostic]]:
    """
    Build a queue-shaped task list while keeping skipped candidates diagnosable.
    """
    seed_intent = infer_seed_intent(seed_url, seed_title)
    normalized_candidates: list[CrawlProgrammeCandidate] = []
    title_cleanup: dict[int, tuple[str, str]] = {}
    for original_candidate in candidates or []:
        candidate = original_candidate.model_copy(deep=True)
        cleaned_title, cleanup_reason = clean_programme_title(candidate.name or "")
        if cleaned_title:
            candidate.name = cleaned_title
        title_cleanup[id(candidate)] = (original_candidate.name or "", cleanup_reason)
        normalized_candidates.append(candidate)

    ranked_all = sorted(
        normalized_candidates,
        key=lambda candidate: (
            seed_level_preference(candidate, seed_intent)[0],
            *detail_candidate_priority(candidate),
        ),
        reverse=True,
    )
    clean_unique: list[CrawlProgrammeCandidate] = []
    clean_variants: list[CrawlProgrammeCandidate] = []
    review_unique: list[CrawlProgrammeCandidate] = []
    review_variants: list[CrawlProgrammeCandidate] = []
    ineligible: list[CrawlProgrammeCandidate] = []
    seen_clean_names: set[str] = set()
    seen_review_names: set[str] = set()

    for candidate in ranked_all:
        eligibility = is_depth_one_eligible(
            candidate,
            allow_non_award_short_courses=allow_non_award_short_courses,
        )
        if not eligibility.eligible:
            ineligible.append(candidate)
            continue
        name_key = normalise_candidate_name(candidate.name or "")
        if eligibility.needsReview:
            if name_key and name_key in seen_review_names:
                review_variants.append(candidate)
            else:
                review_unique.append(candidate)
                if name_key:
                    seen_review_names.add(name_key)
        else:
            if name_key and name_key in seen_clean_names:
                clean_variants.append(candidate)
            else:
                clean_unique.append(candidate)
                if name_key:
                    seen_clean_names.add(name_key)

    ranked = clean_unique + clean_variants + review_unique + review_variants + ineligible
    selected_tasks: list[tuple[CrawlProgrammeCandidate, CrawlDetailExtractionDiagnostic]] = []
    all_tasks: list[CrawlDetailExtractionDiagnostic] = []
    selected_count = 0
    selected_urls: set[str] = set()

    for index, candidate in enumerate(ranked):
        resolved_url = candidate.resolvedUrl or candidate.url or ""
        eligibility = is_depth_one_eligible(
            candidate,
            allow_non_award_short_courses=allow_non_award_short_courses,
        )
        skip_reason = eligibility.skipReason
        selected = False
        if not skip_reason:
            url_key = normalise_crawl_url(resolved_url) if resolved_url else ""
            if url_key and url_key in selected_urls:
                skip_reason = "duplicate of an already planned detail page"
            elif (
                max_detail_pages is not None
                and selected_count >= max_detail_pages
            ):
                skip_reason = f"max_detail_pages cap ({max_detail_pages}) reached"
            else:
                selected = True
                selected_count += 1
                if url_key:
                    selected_urls.add(url_key)

        task = CrawlDetailExtractionDiagnostic(
            taskIndex=index,
            candidateName=candidate.name or "",
            candidateLevel=candidate.level or "",
            candidateUrl=candidate.url or "",
            resolvedUrl=resolved_url,
            sourceUrl=resolved_url,
            source=candidate.source or "",
            candidateKind=candidate.candidateKind or "",
            routeKind=candidate.routeKind or "",
            extractionMode=extraction_mode,
            selected=selected,
            skipReason=skip_reason,
            qualityFlags=eligibility.qualityFlags,
            needsReview=eligibility.needsReview,
            eligibilityScore=eligibility.eligibilityScore,
            consistencyScore=eligibility.consistencyScore,
            consistencyReason=eligibility.consistencyReason,
            status="pending" if selected else "skipped",
            statusDetail="" if selected else "candidate_not_selected",
            seedIntent=seed_intent,
            seedLevelPreference=seed_level_preference(candidate, seed_intent)[1],
            candidateRankingReason=seed_level_preference(candidate, seed_intent)[1],
            pageType="programme_detail",
            candidatesBeforeCompaction=1,
            candidatesAfterFullPageDiscovery=1,
            candidatesLostToCompaction=0,
        )
        original_title, cleanup_reason = title_cleanup.get(
            id(candidate),
            (candidate.name or "", ""),
        )
        if cleanup_reason:
            task.titleCleaned = True
            task.originalTitle = original_title
            task.cleanedTitle = candidate.name or ""
            task.titleCleanupReason = cleanup_reason
        all_tasks.append(task)
        if selected:
            selected_tasks.append((candidate, task))

    return selected_tasks, all_tasks


async def run_detail_extraction(
    context,
    candidates: list[CrawlProgrammeCandidate],
    request: CrawlRequest,
    warnings: list[str],
    runtime: Optional[CrawlRuntimeBudget] = None,
    base_programmes: Optional[list[ExtractedProgram]] = None,
    base_catalog_rows: Optional[list[CatalogCourseRow]] = None,
) -> tuple[
    list[ExtractedProgram],
    list[CatalogCourseRow],
    CrawlDetailExtractionSummary,
    list[CrawlDetailExtractionDiagnostic],
]:
    """
    Sequential, queue-shaped depth-1 detail extraction.

    A positive max_detail_pages value caps the queue. Missing, null, and zero
    mean uncapped; runtime and per-operation timeouts remain the safety layer.
    """
    if runtime:
        runtime.start_detail_phase()
        if request_field_was_explicitly_set(request, "max_runtime_ms"):
            runtime.total_runtime_limit_explicit = True
        if request_field_was_explicitly_set(
            request,
            "max_detail_runtime_ms",
        ):
            runtime.detail_runtime_limit_explicit = True

    extraction_mode = normalize_extraction_mode(
        getattr(request, "extractionMode", "audit")
    )
    requested_cap = request.max_detail_pages
    effective_max_detail_pages = (
        int(requested_cap)
        if requested_cap is not None and int(requested_cap) > 0
        else None
    )
    detail_run_mode = (
        "capped" if effective_max_detail_pages is not None else "uncapped"
    )
    enrichment_active = bool(
        ENABLE_DETAIL_ENRICHMENT and request.enrich_detail_fields
    )
    enrichment_skipped_reason = (
        "temporarily_disabled_for_depth_one_stabilization"
        if not ENABLE_DETAIL_ENRICHMENT
        else "request_disabled"
        if not request.enrich_detail_fields
        else ""
    )
    request_max_runtime_ms = (
        int(request.max_runtime_ms)
        if request_field_was_explicitly_set(request, "max_runtime_ms")
        else None
    )
    request_max_detail_runtime_ms = (
        int(request.max_detail_runtime_ms)
        if request_field_was_explicitly_set(
            request,
            "max_detail_runtime_ms",
        )
        else None
    )

    summary = CrawlDetailExtractionSummary(
        enabled=True,
        depthOneEnabled=True,
        extractionMode=extraction_mode,
        detailRunMode=detail_run_mode,
        detailCapRequested=requested_cap,
        detailCapApplied=effective_max_detail_pages,
        requestMaxRuntimeMs=request_max_runtime_ms,
        requestMaxDetailRuntimeMs=request_max_detail_runtime_ms,
        modelCallCapRequested=request.max_model_calls_per_request,
        modelCallCapApplied=None,
        maxDetailPages=effective_max_detail_pages,
        detailCandidatesFound=len(candidates or []),
        enrichmentEnabled=enrichment_active,
        enrichmentSkipped=not enrichment_active,
        enrichmentSkippedReason=enrichment_skipped_reason,
    )

    selected_tasks, diagnostics = build_detail_extraction_tasks(
        candidates,
        max_detail_pages=effective_max_detail_pages,
        extraction_mode=extraction_mode,
        seed_url=str(request.url),
        allow_non_award_short_courses=bool(
            request.include_non_award_short_courses
        ),
    )

    ready_count = sum(
        1
        for candidate in candidates
        if is_depth_one_eligible(
            candidate,
            allow_non_award_short_courses=bool(
                request.include_non_award_short_courses
            ),
        ).eligible
    )
    summary.readyCandidatesAvailable = ready_count
    summary.eligibleDetailCandidateCount = ready_count
    summary.detailPagesPlanned = len(selected_tasks)
    summary.detailPagesSelected = len(selected_tasks)
    summary.detailCandidatesSelected = len(selected_tasks)
    summary.detailPagesSkipped = sum(1 for task in diagnostics if task.status == "skipped")
    summary.skipped = summary.detailPagesSkipped
    summary.nonAwardShortCourseRejectedCount = sum(
        1
        for task in diagnostics
        if "non_award_short_course" in (task.qualityFlags or [])
    )
    if not enrichment_active:
        for diagnostic in diagnostics:
            diagnostic.fieldEnrichmentSkippedReason = (
                enrichment_skipped_reason
            )
    extracted_programmes: list[ExtractedProgram] = list(base_programmes or [])
    extracted_catalog_rows: list[CatalogCourseRow] = list(base_catalog_rows or [])
    task_record_indices: dict[int, int] = {}
    base_record_indices_by_key: dict[str, int] = {}

    def candidate_record_key(candidate: CrawlProgrammeCandidate) -> str:
        candidate_url = candidate.resolvedUrl or candidate.url or ""
        if candidate_url:
            return f"url:{normalise_crawl_url(candidate_url)}"
        return f"name:{normalise_candidate_name(candidate.name or '')}"

    for candidate in candidates or []:
        if not is_depth_one_eligible(
            candidate,
            allow_non_award_short_courses=bool(
                request.include_non_award_short_courses
            ),
        ).eligible:
            continue
        if extraction_mode == "catalog":
            candidate_base = catalog_row_from_candidate(candidate)
            match_index = next(
                (
                    index
                    for index, row in enumerate(extracted_catalog_rows)
                    if _records_match(row, candidate_base)
                ),
                None,
            )
            if match_index is None:
                extracted_catalog_rows.append(candidate_base)
                match_index = len(extracted_catalog_rows) - 1
            else:
                extracted_catalog_rows[match_index] = merge_catalog_row(
                    extracted_catalog_rows[match_index],
                    candidate_base,
                    source_url=candidate_base.courseUrl,
                )
        else:
            candidate_base = audit_programme_from_candidate(candidate)
            match_index = next(
                (
                    index
                    for index, programme in enumerate(extracted_programmes)
                    if _records_match(programme, candidate_base)
                ),
                None,
            )
            if match_index is None:
                extracted_programmes.append(candidate_base)
                match_index = len(extracted_programmes) - 1
            else:
                extracted_programmes[match_index] = merge_audit_programme(
                    extracted_programmes[match_index],
                    candidate_base,
                    source_url=candidate_base.url,
                )
        base_record_indices_by_key[candidate_record_key(candidate)] = (
            match_index
        )

    active_records = (
        extracted_catalog_rows
        if extraction_mode == "catalog"
        else extracted_programmes
    )
    for diagnostic in diagnostics:
        diagnostic_url = (
            diagnostic.resolvedUrl or diagnostic.candidateUrl or ""
        )
        record_key = (
            f"url:{normalise_crawl_url(diagnostic_url)}"
            if diagnostic_url
            else f"name:{normalise_candidate_name(diagnostic.candidateName)}"
        )
        record_index = base_record_indices_by_key.get(record_key)
        if record_index is None:
            continue
        task_record_indices[diagnostic.taskIndex] = record_index
        diagnostic.parsedResult = active_records[record_index].model_dump()
        if (
            not diagnostic.selected
            and "max_detail_pages cap" in diagnostic.skipReason
        ):
            diagnostic.detailStatus = "skipped"
            diagnostic.detailSourceUsed = "base_listing_fallback"
            diagnostic.baseFallbackUsed = True

    for candidate, diagnostic in selected_tasks:
        if extraction_mode == "catalog":
            candidate_base = catalog_row_from_candidate(candidate)
            match_index = next(
                (
                    index
                    for index, row in enumerate(extracted_catalog_rows)
                    if _records_match(row, candidate_base)
                ),
                None,
            )
            if match_index is None:
                extracted_catalog_rows.append(candidate_base)
                match_index = len(extracted_catalog_rows) - 1
            else:
                extracted_catalog_rows[match_index] = merge_catalog_row(
                    extracted_catalog_rows[match_index],
                    candidate_base,
                    source_url=candidate_base.courseUrl,
                )
            base_record = extracted_catalog_rows[match_index]
        else:
            candidate_base = audit_programme_from_candidate(candidate)
            match_index = next(
                (
                    index
                    for index, programme in enumerate(extracted_programmes)
                    if _records_match(programme, candidate_base)
                ),
                None,
            )
            if match_index is None:
                extracted_programmes.append(candidate_base)
                match_index = len(extracted_programmes) - 1
            else:
                extracted_programmes[match_index] = merge_audit_programme(
                    extracted_programmes[match_index],
                    candidate_base,
                    source_url=candidate_base.url,
                )
            base_record = extracted_programmes[match_index]

        task_record_indices[diagnostic.taskIndex] = match_index
        diagnostic.detailStatus = "not_requested"
        diagnostic.detailSourceUsed = "base_listing_fallback"
        diagnostic.baseFallbackUsed = True
        diagnostic.parsedResult = base_record.model_dump()

    active_records = (
        extracted_catalog_rows
        if extraction_mode == "catalog"
        else extracted_programmes
    )
    summary.baseRowsCreated = len(active_records)
    field_enrichment_cache: dict = {}
    pending_enrichment_inputs: list[dict] = []
    active_context = context
    recovery_contexts: list = []
    detail_pacer = UniversalRequestPacer(
        enabled=bool(int(request.detail_delay_ms or 0) > 0),
        base_delay_ms=int(request.detail_delay_ms or 0),
        min_delay_ms=0,
        max_delay_ms=max(0, min(5000, int(request.detail_delay_ms or 0) * 3)),
    )

    def finalize_task(diag: CrawlDetailExtractionDiagnostic, started: float):
        diag.taskElapsedMs = int((time.monotonic() - started) * 1000)
        if diag.status == "succeeded":
            if diag.detailStatus == "not_requested":
                diag.detailStatus = "success"
            diag.detailError = ""
        elif diag.status == "failed":
            diag.detailStatus = "failed"
            diag.detailError = diag.errorMessage or diag.error
            diag.detailSourceUsed = "base_listing_fallback"
            diag.baseFallbackUsed = True
        elif diag.status == "skipped":
            diag.detailStatus = "skipped"
            diag.detailError = diag.skipReason or diag.errorMessage or diag.error
            if diag.selected:
                diag.detailSourceUsed = "base_listing_fallback"
                diag.baseFallbackUsed = True

    def record_recoverable_error(
        *,
        stage: str,
        url: str,
        error,
        retrying: bool = False,
    ):
        entry = {
            "stage": stage,
            "url": url,
            "error": str(error)[:500],
            "retrying": retrying,
        }
        summary.recoverableErrors.append(entry)
        if not retrying:
            summary.failedStage = stage
            summary.failedTaskUrl = url

    async def render_with_one_retry(
        *,
        candidate_url: str,
        diagnostic: CrawlDetailExtractionDiagnostic,
    ):
        nonlocal active_context
        last_error = None
        for attempt_index in range(2):
            try:
                try:
                    render_coro = render_programme_detail_page_for_markdown(
                        context=active_context,
                        url=candidate_url,
                        warnings=warnings,
                        expand_accordions=bool(request.expand_detail_accordions),
                    )
                except TypeError:
                    render_coro = render_programme_detail_page_for_markdown(
                        context=active_context,
                        url=candidate_url,
                        warnings=warnings,
                    )
                if runtime:
                    result = await asyncio.wait_for(
                        render_coro,
                        timeout=runtime_stage_timeout_seconds(runtime, "detail"),
                    )
                else:
                    result = await render_coro
                if attempt_index > 0:
                    summary.detailRetriesSucceeded += 1
                return result
            except Exception as exc:
                last_error = exc
                error_text = str(exc)
                timed_out = isinstance(
                    exc,
                    (asyncio.TimeoutError, PlaywrightTimeoutError),
                ) or bool(re.search(r"\btimeout|timed out\b", error_text, re.IGNORECASE))
                crashed = bool(re.search(
                    r"target crashed|page crashed|browser.*closed|context.*closed|"
                    r"page\.content|browser has been closed",
                    error_text,
                    re.IGNORECASE,
                ))
                if timed_out:
                    summary.detailRenderTimeoutCount += 1
                if crashed:
                    summary.detailPageCrashCount += 1
                    diagnostic.renderCrash = True
                    diagnostic.renderCrashReason = error_text[:500]

                retryable = timed_out or crashed
                record_recoverable_error(
                    stage="detail_render",
                    url=candidate_url,
                    error=exc,
                    retrying=bool(retryable and attempt_index == 0),
                )
                if not retryable or attempt_index > 0:
                    raise

                summary.detailRetriesAttempted += 1
                await detail_pacer.wait(
                    candidate_url,
                    phase="detail_retry",
                    retry=True,
                )
                diagnostic.pacingRetryCount += 1
                fresh_context, browser_restarted = (
                    await recover_detail_browser_context(active_context)
                )
                if browser_restarted:
                    summary.browserRestartCount += 1
                if fresh_context is not active_context:
                    active_context = fresh_context
                    recovery_contexts.append(fresh_context)
                    diagnostic.recoveredBrowserContext = True

        if last_error:
            raise last_error
        raise RuntimeError("detail render failed without an exception")

    if selected_tasks and not OPENROUTER_API_KEY:
        warnings.append("OPENROUTER_API_KEY is not configured; depth-1 detail model calls will fail.")

    for idx, (candidate, diag) in enumerate(selected_tasks):
        if runtime and runtime.should_stop_detail_queue():
            reason = "max_runtime_ms_exceeded"
            for _remaining_candidate, remaining_diag in selected_tasks[idx:]:
                remaining_diag.status = "skipped"
                remaining_diag.statusDetail = "runtime_limit"
                remaining_diag.skipReason = reason
            summary.stoppedByRuntimeBudget = True
            summary.stoppedReason = reason
            summary.detailStopReason = reason
            summary.detailStopSource = (
                "request"
                if runtime.total_runtime_limit_explicit
                else "internal_default"
            )
            break

        task_started = time.monotonic()
        diag.taskStartedAt = datetime.now(timezone.utc).isoformat()
        resolved_url = diag.resolvedUrl

        if not resolved_url:
            diag.status = "skipped"
            diag.statusDetail = "skipped_no_url"
            diag.skipReason = "candidate has no detail URL"
            diag.warnings.append("Candidate has no URL/resolvedUrl to render.")
            summary.skipped += 1
            summary.detailPagesSkipped += 1
            finalize_task(diag, task_started)
            continue

        diag.status = "running"
        diag.pacingDelayAppliedMs = await detail_pacer.wait(
            resolved_url,
            phase="detail",
        )
        summary.attempted += 1
        summary.detailPagesVisited += 1

        try:
            render_result = await render_with_one_retry(
                candidate_url=resolved_url,
                diagnostic=diag,
            )
            if len(render_result) == 4:
                html, http_status, render_ms, page_warnings = render_result
                render_meta = {}
            else:
                html, http_status, render_ms, page_warnings, render_meta = render_result
        except (asyncio.TimeoutError, PlaywrightTimeoutError):
            diag.status = "failed"
            diag.statusDetail = "render_timed_out"
            diag.error = diag.errorMessage = "Detail render operation timed out."
            diag.taskFailedReason = diag.errorMessage
            summary.failed += 1
            summary.detailPagesFailed += 1
            summary.failedStage = "detail_render"
            summary.failedTaskUrl = resolved_url
            finalize_task(diag, task_started)
            continue
        except Exception as e:
            diag.status = "failed"
            diag.statusDetail = "render_failed"
            diag.error = diag.errorMessage = str(e)[:500]
            diag.taskFailedReason = diag.errorMessage
            summary.failed += 1
            summary.detailPagesFailed += 1
            summary.failedStage = "detail_render"
            summary.failedTaskUrl = resolved_url
            finalize_task(diag, task_started)
            continue

        diag.httpStatus = http_status
        diag.renderTimeMs = render_ms
        diag.renderElapsedMs = render_ms
        diag.sourceUsed = "rendered"
        diag.warnings.extend(page_warnings)
        diag.accordionExpansionElapsedMs = int(
            render_meta.get("accordionExpansionElapsedMs", 0)
        )
        for field_name in [
            "accordionsFound",
            "accordionsExpanded",
            "tabsFound",
            "tabsExpanded",
            "modalsAttempted",
            "modalsExpanded",
        ]:
            setattr(diag, field_name, int(render_meta.get(field_name, 0) or 0))
        diag.expansionErrors = list(render_meta.get("expansionErrors") or [])

        summary.totalDetailRenderTimeMs += render_ms

        if not html or len(html) < 100:
            diag.status = "failed"
            diag.statusDetail = "render_failed"
            diag.error = diag.errorMessage = "Rendered HTML was empty or too short."
            summary.failed += 1
            summary.detailPagesFailed += 1
            finalize_task(diag, task_started)
            continue

        try:
            try:
                markdown, markdown_diagnostics = build_detail_markdown_with_diagnostics(
                    html=html,
                    url=resolved_url,
                    preserve_description=extraction_mode == "audit",
                )
            except TypeError:
                markdown, markdown_diagnostics = build_detail_markdown_with_diagnostics(
                    html=html,
                    url=resolved_url,
                )
        except Exception as e:
            diag.status = "failed"
            diag.statusDetail = "markdown_failed"
            diag.error = diag.errorMessage = str(e)[:500]
            summary.failed += 1
            summary.detailPagesFailed += 1
            finalize_task(diag, task_started)
            continue

        diag.markdownCharsBeforeCompaction = int(
            markdown_diagnostics.get("markdownCharsBeforeCompaction", 0)
        )
        diag.markdownCharsAfterCompaction = int(
            markdown_diagnostics.get("markdownCharsAfterCompaction", len(markdown or ""))
        )
        diag.markdownChars = diag.markdownCharsAfterCompaction
        diag.pageType = str(
            markdown_diagnostics.get("pageType") or "programme_detail"
        )
        diag.rawMarkdownChars = int(
            markdown_diagnostics.get(
                "rawMarkdownChars",
                diag.markdownCharsBeforeCompaction,
            )
        )
        diag.compactedMarkdownChars = int(
            markdown_diagnostics.get(
                "compactedMarkdownChars",
                diag.markdownCharsAfterCompaction,
            )
        )
        diag.compactionStrategy = str(
            markdown_diagnostics.get("compactionStrategy")
            or "semantic_detail_sections"
        )
        diag.chunkCount = int(
            markdown_diagnostics.get("chunkCount", 1) or 1
        )
        diag.sourceUsed = str(markdown_diagnostics.get("sourceUsed") or "rendered")
        diag.htmlCleanupElapsedMs = int(
            markdown_diagnostics.get("htmlCleanupElapsedMs", 0)
        )
        diag.markdownConversionElapsedMs = int(
            markdown_diagnostics.get("markdownConversionElapsedMs", 0)
        )
        diag.markdownCompactionElapsedMs = int(
            markdown_diagnostics.get("markdownCompactionElapsedMs", 0)
        )
        compaction_diagnostics = dict(
            markdown_diagnostics.get("compaction") or {}
        )
        for field_name in [
            "descriptionSectionDetected",
            "descriptionPreserved",
            "descriptionFallbackUsed",
        ]:
            setattr(diag, field_name, bool(compaction_diagnostics.get(field_name, False)))
        diag.descriptionSectionHeading = str(
            compaction_diagnostics.get("descriptionSectionHeading") or ""
        )
        diag.descriptionSectionCharsBefore = int(
            compaction_diagnostics.get("descriptionSectionCharsBefore", 0) or 0
        )
        diag.descriptionSectionCharsAfter = int(
            compaction_diagnostics.get("descriptionSectionCharsAfter", 0) or 0
        )
        diag.descriptionDroppedReason = str(
            compaction_diagnostics.get("descriptionDroppedReason") or ""
        )
        diag.descriptionCandidateBlocks = list(
            compaction_diagnostics.get("descriptionCandidateBlocks") or []
        )
        diag.descriptionSelectedReason = str(
            compaction_diagnostics.get("descriptionSelectedReason") or ""
        )
        diag.descriptionDownrankedReasons = list(
            compaction_diagnostics.get("descriptionDownrankedReasons") or []
        )
        summary.totalMarkdownChars += diag.markdownCharsAfterCompaction

        if getattr(request, "include_detail_markdown_debug", False):
            diag.markdownPreview = (markdown or "")[:2500]

        if not markdown or len(markdown) < 100:
            diag.status = "failed"
            diag.statusDetail = "markdown_failed"
            diag.error = diag.errorMessage = "Detail markdown was empty or too short."
            summary.failed += 1
            summary.detailPagesFailed += 1
            finalize_task(diag, task_started)
            continue

        model_timing = {}
        model_phase_started = time.monotonic()
        try:
            summary.modelCallsAttempted += 1
            if extraction_mode == "catalog":
                try:
                    extraction_coro = extract_single_catalog_row_from_detail_markdown(
                        markdown=markdown,
                        url=resolved_url,
                        candidate=candidate,
                        timing_diagnostics=model_timing,
                    )
                except TypeError:
                    extraction_coro = extract_single_catalog_row_from_detail_markdown(
                        markdown=markdown,
                        url=resolved_url,
                        candidate=candidate,
                    )
            else:
                try:
                    extraction_coro = extract_single_programme_from_detail_markdown(
                        markdown=markdown,
                        url=resolved_url,
                        candidate=candidate,
                        request=request,
                        warnings=warnings,
                        timing_diagnostics=model_timing,
                    )
                except TypeError:
                    extraction_coro = extract_single_programme_from_detail_markdown(
                        markdown=markdown,
                        url=resolved_url,
                        candidate=candidate,
                        request=request,
                        warnings=warnings,
                    )
            if runtime:
                records, model_used, extraction_warnings = await asyncio.wait_for(
                    extraction_coro,
                    timeout=runtime_stage_timeout_seconds(runtime, "detail"),
                )
            else:
                records, model_used, extraction_warnings = await extraction_coro
        except asyncio.TimeoutError:
            diag.modelCallElapsedMs = int(
                model_timing.get(
                    "modelCallElapsedMs",
                    (time.monotonic() - model_phase_started) * 1000,
                )
            )
            diag.parseElapsedMs = int(model_timing.get("parseElapsedMs", 0))
            diag.status = "failed"
            diag.statusDetail = "model_timed_out"
            diag.error = diag.errorMessage = "Detail model extraction operation timed out."
            summary.failed += 1
            summary.detailPagesFailed += 1
            summary.detailModelFailureCount += 1
            summary.failedStage = "detail_model"
            summary.failedTaskUrl = resolved_url
            record_recoverable_error(
                stage="detail_model",
                url=resolved_url,
                error=diag.errorMessage,
            )
            finalize_task(diag, task_started)
            continue
        except ValueError as e:
            diag.modelCallElapsedMs = int(
                model_timing.get(
                    "modelCallElapsedMs",
                    (time.monotonic() - model_phase_started) * 1000,
                )
            )
            diag.parseElapsedMs = int(model_timing.get("parseElapsedMs", 0))
            error_text = str(e)
            if re.search(
                r"could not parse|invalid json|json response|json array|"
                r"recovery found no valid",
                error_text,
                re.IGNORECASE,
            ):
                diag.statusDetail = "parse_failed"
                summary.detailJsonParseFailureCount += 1
            elif (
                "OPENROUTER_API_KEY" in error_text
                or "OpenRouter" in error_text
                or "Model returned" in error_text
            ):
                diag.statusDetail = "model_failed"
                summary.detailModelFailureCount += 1
            else:
                diag.statusDetail = "parse_failed"
                summary.detailJsonParseFailureCount += 1
            diag.status = "failed"
            diag.error = diag.errorMessage = str(e)[:500]
            summary.failed += 1
            summary.detailPagesFailed += 1
            summary.failedStage = (
                "detail_json_parse"
                if diag.statusDetail == "parse_failed"
                else "detail_model"
            )
            summary.failedTaskUrl = resolved_url
            record_recoverable_error(
                stage=summary.failedStage,
                url=resolved_url,
                error=e,
            )
            finalize_task(diag, task_started)
            continue
        except Exception as e:
            diag.modelCallElapsedMs = int(
                model_timing.get(
                    "modelCallElapsedMs",
                    (time.monotonic() - model_phase_started) * 1000,
                )
            )
            diag.parseElapsedMs = int(model_timing.get("parseElapsedMs", 0))
            diag.status = "failed"
            diag.statusDetail = "model_failed"
            diag.error = diag.errorMessage = str(e)[:500]
            summary.failed += 1
            summary.detailPagesFailed += 1
            summary.detailModelFailureCount += 1
            summary.failedStage = "detail_model"
            summary.failedTaskUrl = resolved_url
            record_recoverable_error(
                stage="detail_model",
                url=resolved_url,
                error=e,
            )
            finalize_task(diag, task_started)
            continue

        diag.modelUsed = model_used
        diag.modelCallElapsedMs = int(model_timing.get("modelCallElapsedMs", 0))
        diag.parseElapsedMs = int(model_timing.get("parseElapsedMs", 0))
        diag.warnings.extend(extraction_warnings or [])
        diag.extractedProgrammeCount = len(records or [])

        if records:
            detail_record = records[0]
            raw_page_title = " ".join(
                str(render_meta.get("pageTitle") or "").split()
            ).strip()
            page_title, page_title_cleanup_reason = clean_programme_title(
                raw_page_title
            )
            if page_title_cleanup_reason:
                diag.titleCleaned = True
                diag.originalTitle = raw_page_title
                diag.cleanedTitle = page_title
                diag.titleCleanupReason = page_title_cleanup_reason
            if is_generic_detail_result(
                detail_record,
                resolved_url,
                markdown,
                allow_non_award_short_courses=bool(
                    request.include_non_award_short_courses
                ),
            ):
                is_short_course, short_reasons = classify_non_award_short_course(
                    getattr(detail_record, "courseName", "")
                    or getattr(detail_record, "name", ""),
                    resolved_url,
                    markdown,
                )
                diag.status = "failed"
                diag.statusDetail = (
                    "non_award_short_course"
                    if is_short_course
                    else "generic_detail_result"
                )
                diag.error = diag.errorMessage = (
                    "Detail extraction returned a non-award short course."
                    if is_short_course
                    else "Detail extraction returned a generic category/non-programme row."
                )
                if is_short_course:
                    diag.qualityFlags = list(dict.fromkeys(
                        list(diag.qualityFlags or [])
                        + ["non_award_short_course"]
                    ))
                    diag.warnings.extend(short_reasons)
                    summary.nonAwardShortCourseRejectedCount += 1
                summary.failed += 1
                summary.detailPagesFailed += 1
                finalize_task(diag, task_started)
                continue

            candidate_for_merge = candidate.model_copy(deep=True)
            if page_title and detail_title_should_replace_candidate(candidate, page_title):
                candidate_for_merge.name = page_title
                if extraction_mode == "catalog":
                    detail_record.courseName = page_title
                else:
                    detail_record.name = page_title
                diag.warnings.append(
                    "Detail-page H1/title replaced a weaker or mismatched candidate title."
                )

            ucas_value = extract_ucas_entry_requirement_from_text(markdown)
            if ucas_value and not getattr(detail_record, "ucasEntryRequirements", ""):
                detail_record.ucasEntryRequirements = ucas_value

            merge_started = time.monotonic()
            record_index = task_record_indices.get(diag.taskIndex)
            if extraction_mode == "catalog":
                base_row = (
                    extracted_catalog_rows[record_index]
                    if record_index is not None
                    and 0 <= record_index < len(extracted_catalog_rows)
                    else catalog_row_from_candidate(candidate_for_merge)
                )
                if (
                    page_title
                    and candidate_for_merge.name == page_title
                    and normalise_candidate_name(base_row.courseName)
                    == normalise_candidate_name(candidate.name)
                ):
                    base_row.courseName = page_title
                merged_row = merge_catalog_row(
                    base_row,
                    detail_record,
                    source_url=resolved_url,
                )
                cleaned_name, cleanup_reason = clean_programme_title(
                    merged_row.courseName
                )
                if cleaned_name:
                    merged_row.courseName = cleaned_name
                if cleanup_reason:
                    diag.titleCleaned = True
                    diag.originalTitle = diag.originalTitle or detail_record.courseName
                    diag.cleanedTitle = cleaned_name
                    diag.titleCleanupReason = cleanup_reason
                diag.mergeElapsedMs = int((time.monotonic() - merge_started) * 1000)
                diag.detailFieldsMerged = merged_detail_field_names(
                    base_row,
                    merged_row,
                )
                diag.detailStatus = (
                    "success" if diag.detailFieldsMerged else "partial"
                )
                diag.detailSourceUsed = (
                    "merged" if diag.detailFieldsMerged else "detail_page"
                )
                diag.baseFallbackUsed = False
                if record_index is None:
                    extracted_catalog_rows.append(merged_row)
                    record_index = len(extracted_catalog_rows) - 1
                    task_record_indices[diag.taskIndex] = record_index
                else:
                    extracted_catalog_rows[record_index] = merged_row
                if enrichment_active:
                    target_fields = critical_detail_fields_missing(
                        merged_row,
                        extraction_mode,
                    )
                    programme_context = build_programme_scope_context(
                        candidate_name=candidate_for_merge.name or "",
                        detail_name=page_title or merged_row.courseName,
                        url=resolved_url,
                        level=merged_row.levelOfStudy or candidate_for_merge.level,
                        location=merged_row.location,
                        mode=merged_row.modeOfStudy,
                    )
                    pending_enrichment_inputs.append({
                        "programmeKey": f"catalog:{record_index}:{resolved_url}",
                        "programmeName": merged_row.courseName,
                        "programmeUrl": resolved_url,
                        "record": merged_row,
                        "recordIndex": record_index,
                        "targetFields": target_fields,
                        "links": list(render_meta.get("links") or []),
                        "programmeContext": programme_context,
                        "diagnostic": diag,
                    })
                    diag.fieldSources = build_detail_field_sources(
                        merged_row, resolved_url, extraction_mode
                    )
                else:
                    diag.fieldEnrichmentSkippedReason = (
                        enrichment_skipped_reason
                    )
                    diag.fieldSources = build_detail_field_sources(
                        merged_row, resolved_url, extraction_mode
                    )
                diag.extractedProgrammeName = merged_row.courseName
                diag.parsedResult = merged_row.model_dump()
            else:
                base_programme = (
                    extracted_programmes[record_index]
                    if record_index is not None
                    and 0 <= record_index < len(extracted_programmes)
                    else audit_programme_from_candidate(candidate_for_merge)
                )
                if (
                    page_title
                    and candidate_for_merge.name == page_title
                    and normalise_candidate_name(base_programme.name)
                    == normalise_candidate_name(candidate.name)
                ):
                    base_programme.name = page_title
                merged_programme = merge_audit_programme(
                    base_programme,
                    detail_record,
                    source_url=resolved_url,
                )
                cleaned_name, cleanup_reason = clean_programme_title(
                    merged_programme.name
                )
                if cleaned_name:
                    merged_programme.name = cleaned_name
                if cleanup_reason:
                    diag.titleCleaned = True
                    diag.originalTitle = diag.originalTitle or detail_record.name
                    diag.cleanedTitle = cleaned_name
                    diag.titleCleanupReason = cleanup_reason
                diag.mergeElapsedMs = int((time.monotonic() - merge_started) * 1000)
                diag.detailFieldsMerged = merged_detail_field_names(
                    base_programme,
                    merged_programme,
                )
                diag.detailStatus = (
                    "success" if diag.detailFieldsMerged else "partial"
                )
                diag.detailSourceUsed = (
                    "merged" if diag.detailFieldsMerged else "detail_page"
                )
                diag.baseFallbackUsed = False
                if record_index is None:
                    extracted_programmes.append(merged_programme)
                    record_index = len(extracted_programmes) - 1
                    task_record_indices[diag.taskIndex] = record_index
                else:
                    extracted_programmes[record_index] = merged_programme
                if enrichment_active:
                    target_fields = critical_detail_fields_missing(
                        merged_programme,
                        extraction_mode,
                    )
                    programme_context = build_programme_scope_context(
                        candidate_name=candidate_for_merge.name or "",
                        detail_name=page_title or merged_programme.name,
                        url=resolved_url,
                        level=merged_programme.level or candidate_for_merge.level,
                        location=merged_programme.location,
                        mode=merged_programme.mode,
                        broad_subject=merged_programme.broad_subject,
                    )
                    pending_enrichment_inputs.append({
                        "programmeKey": f"audit:{record_index}:{resolved_url}",
                        "programmeName": merged_programme.name,
                        "programmeUrl": resolved_url,
                        "record": merged_programme,
                        "recordIndex": record_index,
                        "targetFields": target_fields,
                        "links": list(render_meta.get("links") or []),
                        "programmeContext": programme_context,
                        "diagnostic": diag,
                    })
                    diag.fieldSources = build_detail_field_sources(
                        merged_programme, resolved_url, extraction_mode
                    )
                else:
                    diag.fieldEnrichmentSkippedReason = (
                        enrichment_skipped_reason
                    )
                    diag.fieldSources = build_detail_field_sources(
                        merged_programme, resolved_url, extraction_mode
                    )
                diag.extractedProgrammeName = merged_programme.name
                diag.parsedResult = merged_programme.model_dump()

            diag.status = "succeeded"
            diag.statusDetail = "extracted"
            summary.extracted += 1
            summary.detailPagesSucceeded += 1
        else:
            diag.status = "failed"
            diag.statusDetail = "no_programme_found"
            diag.error = diag.errorMessage = "No programme record was parsed from the detail page."
            summary.failed += 1
            summary.detailPagesFailed += 1

        finalize_task(diag, task_started)

    if enrichment_active and pending_enrichment_inputs:
        enrichment_started = time.monotonic()
        try:
            plan = build_cross_programme_enrichment_plan(
                pending_enrichment_inputs,
                max_links_per_programme=int(
                    request.max_field_enrichment_links_per_programme
                ),
            )
        except Exception as exc:
            record_recoverable_error(
                stage="field_enrichment_planning",
                url="",
                error=exc,
            )
            plan = {
                "programmes": pending_enrichment_inputs,
                "pages": {},
                "uniquePagesDiscovered": 0,
                "duplicateFetchesAvoided": 0,
            }
        summary.uniqueEnrichmentPagesDiscovered = int(
            plan.get("uniquePagesDiscovered", 0)
        )
        summary.enrichmentCandidatesFound = int(
            plan.get("enrichmentCandidatesFound", 0)
        )
        summary.enrichmentCandidatesAccepted = int(
            plan.get("enrichmentCandidatesAccepted", 0)
        )
        summary.enrichmentCandidatesRejected = int(
            plan.get("enrichmentCandidatesRejected", 0)
        )
        summary.enrichmentCandidateTypes = dict(
            plan.get("enrichmentCandidateTypes") or {}
        )
        summary.enrichmentRejectReasons = dict(
            plan.get("enrichmentRejectReasons") or {}
        )
        summary.enrichmentConfidence = list(
            plan.get("enrichmentConfidence") or []
        )
        summary.enrichmentSelectionReasons = list(
            plan.get("enrichmentSelectionReasons") or []
        )
        summary.uniqueEnrichmentPagesSelected = sum(
            1 for page in (plan.get("pages") or {}).values()
            if page.get("selected")
        )
        summary.enrichmentPagesPlanned = summary.uniqueEnrichmentPagesSelected
        summary.enrichmentAvoidedDuplicateFetches = int(
            plan.get("duplicateFetchesAvoided", 0)
        )
        try:
            execution_stats = await execute_unique_enrichment_pages(
                browser_context=active_context,
                plan=plan,
                request=request,
                runtime=runtime,
                warnings=warnings,
                cache=field_enrichment_cache,
            )
        except Exception as exc:
            record_recoverable_error(
                stage="field_enrichment_execution",
                url="",
                error=exc,
            )
            execution_stats = {
                "pagesRendered": 0,
                "pagesFromCache": 0,
                "pagesParsed": 0,
                "pagesSkipped": 0,
                "skippedPages": [],
                "pagesFailed": len(plan.get("pages") or {}),
                "pagesTimedOut": 0,
                "rulesExtracted": 0,
                "totalRenderElapsedMs": 0,
                "totalModelElapsedMs": 0,
            }
        try:
            updated_items, match_stats = apply_cross_programme_enrichment_plan(
                plan=plan,
                extraction_mode=extraction_mode,
            )
        except Exception as exc:
            record_recoverable_error(
                stage="field_enrichment_matching",
                url="",
                error=exc,
            )
            updated_items = []
            match_stats = {
                "rulesMatched": 0,
                "fieldsFilled": 0,
                "ruleMatchElapsedMs": 0,
            }
        for item in updated_items:
            record_index = int(item.get("recordIndex", -1))
            if extraction_mode == "catalog" and 0 <= record_index < len(extracted_catalog_rows):
                extracted_catalog_rows[record_index] = item["record"]
                item["diagnostic"].parsedResult = item["record"].model_dump()
            elif extraction_mode == "audit" and 0 <= record_index < len(extracted_programmes):
                extracted_programmes[record_index] = item["record"]
                item["diagnostic"].parsedResult = item["record"].model_dump()

        summary.uniqueEnrichmentPagesRendered = int(execution_stats["pagesRendered"])
        summary.uniqueEnrichmentPagesFromCache = int(execution_stats["pagesFromCache"])
        summary.uniqueEnrichmentPagesFailed = int(execution_stats["pagesFailed"])
        summary.uniqueEnrichmentPagesTimedOut = int(execution_stats["pagesTimedOut"])
        summary.enrichmentPagesRendered = int(execution_stats["pagesRendered"])
        summary.enrichmentPagesParsed = int(execution_stats["pagesParsed"])
        summary.enrichmentPagesSkipped = list(
            execution_stats.get("skippedPages") or []
        )
        if summary.enrichmentPagesPlanned == 0:
            summary.enrichmentCompletionStatus = "not_applicable"
        elif (
            summary.enrichmentPagesParsed
            == summary.enrichmentPagesPlanned
        ):
            summary.enrichmentCompletionStatus = "complete"
        elif (
            summary.enrichmentPagesRendered == 0
            and summary.uniqueEnrichmentPagesFromCache == 0
            and summary.enrichmentPagesSkipped
        ):
            summary.enrichmentCompletionStatus = "skipped"
        else:
            summary.enrichmentCompletionStatus = "partial"
        summary.uniqueEnrichmentRulesExtracted = int(execution_stats["rulesExtracted"])
        summary.uniqueEnrichmentRulesMatched = int(match_stats["rulesMatched"])
        summary.uniqueEnrichmentFieldsFilled = int(match_stats["fieldsFilled"])
        summary.enrichmentRulesExtracted = summary.uniqueEnrichmentRulesExtracted
        summary.enrichmentRulesMatched = summary.uniqueEnrichmentRulesMatched
        summary.enrichmentFieldsFilled = summary.uniqueEnrichmentFieldsFilled
        summary.enrichmentTotalUniqueRenderElapsedMs = int(
            execution_stats["totalRenderElapsedMs"]
        )
        summary.enrichmentTotalUniqueModelElapsedMs = int(
            execution_stats["totalModelElapsedMs"]
        )
        summary.enrichmentTotalRuleMatchElapsedMs = int(
            match_stats["ruleMatchElapsedMs"]
        )
        summary.enrichmentTotalElapsedMs = int(
            (time.monotonic() - enrichment_started) * 1000
        )
        summary.uniqueEnrichmentPages = [
            {
                key: value
                for key, value in page.items()
                if key != "rules"
            }
            for page in (plan.get("pages") or {}).values()
        ]
    else:
        summary.enrichmentCompletionStatus = (
            "skipped"
            if not enrichment_active
            else "not_applicable"
        )
        records = (
            extracted_catalog_rows
            if extraction_mode == "catalog"
            else extracted_programmes
        )
        successful_diagnostics = [
            diagnostic for diagnostic in diagnostics
            if diagnostic.status == "succeeded"
        ]
        for record, diagnostic in zip(records, successful_diagnostics):
            update_essential_field_diagnostics(
                diagnostic,
                record,
                extraction_mode,
            )

    for diagnostic in diagnostics:
        if diagnostic.status == "skipped":
            diagnostic.detailStatus = "skipped"
            diagnostic.detailError = (
                diagnostic.skipReason
                or diagnostic.errorMessage
                or diagnostic.error
            )
            if diagnostic.selected:
                diagnostic.detailSourceUsed = "base_listing_fallback"
                diagnostic.baseFallbackUsed = True

    if extraction_mode == "catalog":
        for row in extracted_catalog_rows:
            row.fees = clean_catalog_fee_values(row.fees)

    summary.requestPacing = {
        "detail": detail_pacer.diagnostics(),
        "enrichment": (
            execution_stats.get("requestPacing", {})
            if "execution_stats" in locals()
            and isinstance(execution_stats, dict)
            else {}
        ),
    }
    summary.detailTotalTaskElapsedMs = sum(task.taskElapsedMs for task in diagnostics)
    summary.detailTotalRenderElapsedMs = sum(task.renderElapsedMs for task in diagnostics)
    summary.detailTotalAccordionExpansionElapsedMs = sum(
        task.accordionExpansionElapsedMs for task in diagnostics
    )
    summary.detailTotalModelElapsedMs = sum(task.modelCallElapsedMs for task in diagnostics)
    summary.detailTotalParseElapsedMs = sum(task.parseElapsedMs for task in diagnostics)
    summary.detailTotalCompactionElapsedMs = sum(
        task.markdownCompactionElapsedMs for task in diagnostics
    )
    summary.detailTotalFieldEnrichmentElapsedMs = sum(
        task.fieldEnrichmentElapsedMs for task in diagnostics
    )
    summary.detailTotalFieldEnrichmentModelElapsedMs = sum(
        task.fieldEnrichmentModelElapsedMs for task in diagnostics
    )
    selected_diagnostics = [task for task in diagnostics if task.selected]
    summary.detailPagesAttempted = sum(
        1
        for task in selected_diagnostics
        if task.status in {"succeeded", "failed", "running"}
    )
    summary.detailPagesVisited = summary.detailPagesAttempted
    summary.attempted = summary.detailPagesAttempted
    summary.detailPagesSucceeded = sum(
        1 for task in selected_diagnostics if task.status == "succeeded"
    )
    summary.detailPagesFailed = sum(
        1 for task in selected_diagnostics if task.status == "failed"
    )
    summary.extracted = summary.detailPagesSucceeded
    summary.failed = summary.detailPagesFailed
    summary.detailPagesSkipped = sum(
        1 for task in diagnostics if task.status == "skipped"
    )
    summary.skipped = summary.detailPagesSkipped
    skipped_reasons: dict[str, int] = {}
    for task in diagnostics:
        if task.status != "skipped":
            continue
        reason = task.skipReason or task.statusDetail or "unspecified"
        skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1
    summary.detailSkippedReasons = skipped_reasons
    summary.baseFallbackRowsUsed = len({
        task_record_indices[task.taskIndex]
        for task in diagnostics
        if task.taskIndex in task_record_indices
        and task.baseFallbackUsed
    })
    final_records = (
        extracted_catalog_rows
        if extraction_mode == "catalog"
        else extracted_programmes
    )
    summary.finalRowsReturned = len(final_records)
    summary.rowsDroppedAfterCandidateDiscovery = sum(
        1
        for _candidate, task in selected_tasks
        if task.taskIndex not in task_record_indices
    )
    summary.rowDropReasons = (
        {"missing base row": summary.rowsDroppedAfterCandidateDiscovery}
        if summary.rowsDroppedAfterCandidateDiscovery
        else {}
    )
    summary.rowPreservationStatus = (
        "complete"
        if summary.rowsDroppedAfterCandidateDiscovery == 0
        else "incomplete"
    )

    if summary.detailPagesPlanned <= 0:
        summary.detailCompletionStatus = "failed"
    elif summary.detailPagesAttempted < summary.detailPagesPlanned:
        summary.detailCompletionStatus = "partial"
    else:
        summary.detailCompletionStatus = "complete"
    if summary.detailPagesPlanned <= 0:
        summary.depthOneStatus = "skipped"
    elif summary.rowsDroppedAfterCandidateDiscovery > 0:
        summary.depthOneStatus = "incomplete_rows"
    elif (
        summary.stoppedByRuntimeBudget
        and summary.detailPagesAttempted < summary.detailPagesPlanned
    ):
        summary.depthOneStatus = "partial_runtime_stop"
    elif summary.detailPagesFailed > 0 or summary.baseFallbackRowsUsed > 0:
        summary.depthOneStatus = "complete_with_fallbacks"
    elif summary.detailPagesAttempted < summary.detailPagesPlanned:
        summary.depthOneStatus = "partial_fields"
    else:
        summary.depthOneStatus = "complete"
    summary.depthOneReady = bool(
        summary.rowPreservationStatus == "complete"
        and summary.finalRowsReturned >= summary.baseRowsCreated
    )
    closed_context_ids: set[int] = set()
    for recovery_context in recovery_contexts:
        if recovery_context is context:
            continue
        if id(recovery_context) in closed_context_ids:
            continue
        closed_context_ids.add(id(recovery_context))
        try:
            await recovery_context.close()
        except Exception:
            pass
    return extracted_programmes, extracted_catalog_rows, summary, diagnostics


async def run_capped_detail_extraction(*args, **kwargs):
    """Backward-compatible alias; detail extraction is now optionally capped."""
    return await run_detail_extraction(*args, **kwargs)


def is_probable_homepage_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url or ""))
        path = (parsed.path or "/").strip()
        return path in {"", "/"}
    except Exception:
        return False


def classify_route_kind(
    text: str,
    url: str,
    raw: Optional[dict] = None,
    source: str = "",
) -> tuple[str, str, list[str]]:
    """
    Classify a candidate route into programme, next-source, support, or reject buckets.
    """
    del source

    raw = raw or {}
    reasons: list[str] = []
    text_clean = " ".join(str(text or "").split()).strip()
    url_clean = str(url or "").strip()
    joined = f"{text_clean} {url_clean}".lower()

    try:
        if PROGRAMME_CANDIDATE_MEDIA_REJECT_PATTERNS.search(joined):
            return "reject", "media_asset", ["media/image/banner route"]
    except NameError:
        pass

    content_type_id = ""
    try:
        sys_obj = raw.get("sys") if isinstance(raw, dict) else {}
        if isinstance(sys_obj, dict):
            content_type_id = str(sys_obj.get("contentTypeId") or "").strip().lower()
        if not content_type_id and isinstance(raw, dict):
            content_type_id = str(raw.get("contentTypeId") or "").strip().lower()
    except Exception:
        content_type_id = ""

    if content_type_id in {"programme", "programmeonline", "programmeresearch", "program", "course"}:
        reasons.append(f"explicit API programme contentTypeId={content_type_id}")
        return "programme_record_api", "api_programme_record", reasons

    if content_type_id in {
        "news",
        "event",
        "blog",
        "article",
        "contentpage",
        "siteconfig",
        "listingprogrammes",
        "listingprogramme",
        "listing",
        "image",
        "asset",
        "media",
        "file",
        "document",
    }:
        return "reject", "unknown", [f"non-programme API contentTypeId={content_type_id}"]

    parent_context_programme_bearing = bool(
        isinstance(raw, dict)
        and (
            raw.get("programmeContext")
            or raw.get("parentContextProgrammeBearing")
            or is_programme_listing_context(str(raw.get("parentContext") or ""))
        )
    )

    if is_pagination_link_text(text_clean):
        return "source_page", "listing_page", ["pagination link text"]

    if is_generic_browse_or_category_label(text_clean):
        return "source_page", "listing_page", ["generic browse/category link text"]

    if is_search_or_listing_url(url_clean):
        return "source_page", "search_page", ["search/listing URL"]

    generic_reject_reason = generic_non_programme_candidate_reason(
        text_clean,
        url_clean,
    )
    if generic_reject_reason:
        return "reject", "unknown", [generic_reject_reason]

    explicit_detail_reason = explicit_programme_detail_route_reason(text_clean, url_clean)
    if explicit_detail_reason:
        route_reason = (
            "academic-year course detail route"
            if "academic-year" in explicit_detail_reason
            else explicit_detail_reason
        )
        return "programme_detail", "course_detail", [route_reason]

    opaque_detail_reason = opaque_cms_programme_detail_match_reason(
        text_clean,
        url_clean,
        parent_context_programme_bearing=parent_context_programme_bearing,
    )
    if opaque_detail_reason:
        return "programme_detail", "course_detail", [
            opaque_detail_reason,
            "programme-bearing parent context",
            "programme-like link text",
        ]

    if is_broad_programme_category_url(text_clean, url_clean):
        return "source_page", "listing_page", ["broad programme category route"]

    if IRRELEVANT_ROUTE_RE.search(url_clean):
        return "reject", "news_page", ["irrelevant route pattern"]

    if SUPPORT_ENRICHMENT_ROUTE_RE.search(url_clean) or SUPPORT_ENRICHMENT_ROUTE_RE.search(text_clean):
        return "support_enrichment", "support_page", ["support/enrichment route"]

    if re.search(r"/(study/)?subjects?/[^?#]+/?$", url_clean, re.IGNORECASE):
        return "source_page", "subject_page", ["subject route should be analysed as source, not programme detail"]

    if re.search(r"/(study/)?subjects?/?$", url_clean, re.IGNORECASE):
        return "source_page", "listing_page", ["subject listing route"]

    if re.search(r"/search/(programmes?|programs?)|course-search|course-finder|find-a-course", url_clean, re.IGNORECASE):
        return "source_page", "search_page", ["programme search route"]

    if re.search(r"/(undergraduate|postgraduate)/?$", url_clean, re.IGNORECASE):
        return "source_page", "listing_page", ["level listing route"]

    if re.search(r"/(schools?|facult(y|ies)|departments?)/[^?#]+/?$", url_clean, re.IGNORECASE):
        return "source_page", "faculty_school", ["school/faculty/department route"]

    if re.search(r"/(catalogue|catalog|offre-de-formation|formations?|diplomes?)", url_clean, re.IGNORECASE):
        return "source_page", "listing_page", ["catalogue/listing route"]

    if SOURCE_ROUTE_RE.search(url_clean):
        return "source_page", "listing_page", ["source/listing URL pattern"]

    return "unknown", "unknown", ["no strong route classification"]


def score_programme_candidate(
    name: str,
    url: str,
    source: str,
    raw: Optional[dict] = None,
) -> tuple[int, list[str], str, str]:
    """
    Score a discovered item as a likely programme candidate.

    This is stricter than raw link scoring.
    It should reject support/admissions/fee pages from final candidates
    unless source='api' and raw metadata explicitly identifies the item as a programme.
    """
    raw = raw or {}
    reasons: list[str] = []
    confidence = 0

    name_clean = " ".join(str(name or "").split()).strip()
    url_clean = str(url or "").strip()
    lower_name = name_clean.lower()
    lower_url = url_clean.lower()

    content_type_id = ""
    try:
        sys_obj = raw.get("sys") if isinstance(raw, dict) else {}
        if isinstance(sys_obj, dict):
            content_type_id = str(sys_obj.get("contentTypeId") or "").lower()
        if not content_type_id:
            content_type_id = str(raw.get("contentTypeId") or "").lower()
    except Exception:
        content_type_id = ""

    api_explicit_programme = content_type_id in {
        "programme",
        "programmeonline",
        "programmeresearch",
        "program",
        "course",
    }

    candidate_kind, route_kind, route_reasons = classify_route_kind(
        text=name_clean,
        url=url_clean,
        raw=raw,
        source=source,
    )
    reasons.extend(route_reasons)

    if candidate_kind == "reject":
        confidence -= 100
        reasons.append(f"route rejected as {route_kind}")

    if candidate_kind == "support_enrichment":
        confidence -= 80
        reasons.append("support/enrichment route excluded from programme candidates")

    if candidate_kind == "source_page":
        confidence -= 70
        reasons.append("source/intermediate route excluded from programme candidates")

    if candidate_kind == "programme_detail":
        confidence += 30
        reasons.append("classified as programme detail route")

    if candidate_kind == "programme_record_api":
        confidence += 50
        reasons.append("classified as explicit API programme record")

    if PROGRAMME_CANDIDATE_MEDIA_REJECT_PATTERNS.search(url_clean):
        confidence -= 100
        reasons.append("media/image/banner URL pattern")

    if PROGRAMME_CANDIDATE_MEDIA_REJECT_PATTERNS.search(name_clean):
        confidence -= 80
        reasons.append("media/image/banner title pattern")

    if api_explicit_programme:
        confidence += 50
        reasons.append(f"API contentTypeId={content_type_id}")

    if name_clean:
        confidence += 10
        reasons.append("has name/title")

    if len(name_clean) >= 8:
        confidence += 5
        reasons.append("meaningful name length")

    if PROGRAMME_CANDIDATE_TITLE_DEGREE_RE.search(name_clean):
        confidence += 25
        reasons.append("degree/programme title signal")

    if any(token in lower_name for token in [
        "bachelor", "master", "degree", "honours", "undergraduate",
        "postgraduate", "foundation", "diploma", "certificate",
        "engineering", "management", "business", "science", "design",
        "medicine", "law", "psychology", "education", "computing",
    ]):
        confidence += 10
        reasons.append("programme-like title keywords")

    if url_clean:
        confidence += 10
        reasons.append("has URL")

    explicit_detail_reason = explicit_programme_detail_route_reason(name_clean, url_clean)
    parent_context_programme_bearing = bool(
        raw.get("programmeContext")
        or raw.get("parentContextProgrammeBearing")
        or is_programme_listing_context(str(raw.get("parentContext") or ""))
    )
    opaque_detail_reason = opaque_cms_programme_detail_match_reason(
        name_clean,
        url_clean,
        parent_context_programme_bearing=parent_context_programme_bearing,
    )

    if PROGRAMME_CANDIDATE_POSITIVE_URL_PATTERNS.search(url_clean) or explicit_detail_reason or opaque_detail_reason:
        confidence += 25
        reasons.append(explicit_detail_reason or opaque_detail_reason or "programme-like URL path")

    if re.search(r"-(ba|bsc|beng|meng|ma|msc|mba|llm|phd|hnd|hnc|pgdip|pgcert)(/|$)", lower_url):
        confidence += 20
        reasons.append("degree code in URL slug")

    if PROGRAMME_CANDIDATE_REJECT_PATTERNS.search(url_clean):
        if source == "api" and api_explicit_programme:
            confidence -= 15
            reasons.append("support-like URL but explicit API programme")
        elif candidate_kind == "programme_detail" and explicit_detail_reason:
            reasons.append("broad reject pattern ignored for explicit programme detail route")
        else:
            confidence -= 60
            reasons.append("support/admissions/fee/non-programme URL pattern")

    generic_names = {
        "foundation",
        "undergraduate",
        "postgraduate",
        "study",
        "subjects",
        "programmes",
        "programs",
        "courses",
        "fees",
        "funding",
        "apply",
        "search",
        "clearing",
        "degree apprenticeships",
    }
    if lower_name in generic_names and not api_explicit_programme:
        confidence -= 40
        reasons.append("generic category label")

    generic_non_programme_titles = {
        "search all programmes",
        "search all programs",
        "listing",
        "programme listing",
        "program listing",
        "site search",
    }

    if lower_name in generic_non_programme_titles:
        confidence -= 80
        reasons.append("generic search/listing shell title")

    if "banner" in lower_name and not PROGRAMME_CANDIDATE_POSITIVE_URL_PATTERNS.search(url_clean):
        confidence -= 80
        reasons.append("banner/media title without programme URL")

    if not name_clean:
        confidence -= 30
        reasons.append("missing name")

    if source == "api":
        confidence += 15
        reasons.append("captured API source")
    elif source == "anchor":
        confidence += 5
        reasons.append("anchor source")
    elif source == "text_block":
        confidence += 0
        reasons.append("text block source")

    confidence = max(0, min(100, confidence))
    return confidence, reasons, candidate_kind, route_kind


def extract_value_by_keys(obj: dict, keys: list[str]) -> str:
    """
    Return first string-like value from obj matching any key case-insensitively.
    """
    if not isinstance(obj, dict):
        return ""

    lower_map = {str(k).lower(): v for k, v in obj.items()}

    for key in keys:
        val = lower_map.get(key.lower())
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, (int, float)):
            return str(val)

    return ""


def extract_url_from_api_record(record: dict, seed_url: str) -> str:
    """
    Extract a programme URL from common CMS/API record shapes.

    Handles direct URL fields and nested sys.uri structures.
    """
    from urllib.parse import urljoin

    if not isinstance(record, dict):
        return ""

    nested_search_url = first_url_from_api_record(record)
    if nested_search_url:
        return urljoin(seed_url, nested_search_url)

    direct = extract_value_by_keys(record, [
        "url", "href", "link", "path", "uri", "permalink",
        "courseUrl", "programmeUrl", "programUrl",
    ])
    if direct:
        return urljoin(seed_url, direct)

    sys_obj = record.get("sys")
    if isinstance(sys_obj, dict):
        sys_uri = extract_value_by_keys(sys_obj, ["uri", "path", "url"])
        if sys_uri:
            return urljoin(seed_url, sys_uri)

    entry = record.get("entry")
    if isinstance(entry, dict):
        entry_url = extract_url_from_api_record(entry, seed_url)
        if entry_url:
            return entry_url

    for key in ["link", "page", "programme", "program", "course"]:
        nested = record.get(key)
        if isinstance(nested, dict):
            nested_url = extract_url_from_api_record(nested, seed_url)
            if nested_url:
                return nested_url

    return ""


def extract_name_from_api_record(record: dict) -> str:
    """
    Extract a programme name/title from common API record shapes.
    """
    if not isinstance(record, dict):
        return ""

    name = extract_value_by_keys(record, [
        "title", "entryTitle", "name", "displayName",
        "courseTitle", "programmeTitle", "programTitle",
        "courseName", "programmeName", "programName",
        "label", "awardTitle",
    ])
    if name:
        return name

    sys_obj = record.get("sys")
    if isinstance(sys_obj, dict):
        sys_name = extract_value_by_keys(sys_obj, [
            "title", "entryTitle", "name", "displayName",
        ])
        if sys_name:
            return sys_name

    entry = record.get("entry")
    if isinstance(entry, dict):
        return extract_name_from_api_record(entry)

    return ""


def is_asset_or_media_api_record(record: dict) -> bool:
    """
    Return True if an API record is clearly an asset/media/document record,
    not a programme/course record.
    """
    if not isinstance(record, dict):
        return False

    sys_obj = record.get("sys")
    content_type_id = ""

    if isinstance(sys_obj, dict):
        content_type_id = str(sys_obj.get("contentTypeId") or "").strip().lower()

        data_format = str(sys_obj.get("dataFormat") or "").strip().lower()
        if data_format in {"asset", "media", "image", "file"}:
            return True

    if content_type_id in PROGRAMME_CANDIDATE_ASSET_CONTENT_TYPES:
        return True

    url = extract_url_from_api_record(record, "")
    title = extract_name_from_api_record(record)

    joined = f"{url} {title}".lower()

    if PROGRAMME_CANDIDATE_MEDIA_REJECT_PATTERNS.search(joined):
        return True

    if "asset" in record and any(k in record for k in ["altText", "transformations", "caption"]):
        return True

    return False


def extract_level_from_api_record(record: dict) -> str:
    """
    Extract or infer level from API record fields.
    """
    if not isinstance(record, dict):
        return ""

    raw = extract_value_by_keys(record, [
        "level", "studyLevel", "qualification", "award", "degree",
    ])
    name = extract_name_from_api_record(record)
    url = extract_url_from_api_record(record, "")

    if raw:
        return normalise_level(f"{raw} {name} {url}") or normalise_level(raw)

    pieces = []
    pieces.extend([name, url])

    sys_obj = record.get("sys")
    if isinstance(sys_obj, dict):
        pieces.append(str(sys_obj.get("uri") or ""))
        pieces.append(str(sys_obj.get("contentTypeId") or ""))

    joined = " ".join(pieces)
    return normalise_level(joined)


def looks_like_api_programme_record(record: dict) -> bool:
    """
    Conservative check for whether an API dict is likely a programme record.
    """
    if not isinstance(record, dict):
        return False

    if is_asset_or_media_api_record(record):
        return False

    name = extract_name_from_api_record(record)
    url = extract_url_from_api_record(record, "")

    sys_obj = record.get("sys")
    content_type_id = ""
    if isinstance(sys_obj, dict):
        content_type_id = str(sys_obj.get("contentTypeId") or "").lower()

    if content_type_id in {
        "image",
        "asset",
        "media",
        "video",
        "document",
        "file",
        "listingprogrammes",
        "listingprogramme",
        "listing",
        "siteconfig",
        "contentpage",
        "sublandingpage",
        "homepage",
    }:
        return False

    if content_type_id in {
        "programme",
        "programmeonline",
        "programmeresearch",
        "program",
        "course",
    }:
        return True

    if name and url and (
        PROGRAMME_CANDIDATE_TITLE_DEGREE_RE.search(name)
        or PROGRAMME_CANDIDATE_POSITIVE_URL_PATTERNS.search(url)
        or explicit_programme_detail_route_reason(name, url)
    ):
        return True

    if name and any(x in name.lower() for x in [
        "bachelor", "master", "degree", "diploma", "certificate",
        "programme", "program", "course",
    ]):
        return True

    return False


def extract_programme_candidates_from_json(
    data,
    seed_url: str,
    source_api_url: str,
    max_candidates: int = 500,
) -> list[CrawlProgrammeCandidate]:
    """
    Recursively walk captured API JSON and extract likely programme candidates.

    This should handle:
    - Heriot-Watt Contensis API records under items[]
    - generic JSON arrays of programme/course records
    - nested entry/sys.uri records
    """
    candidates: list[CrawlProgrammeCandidate] = []
    seen_object_ids: set[int] = set()

    def walk(node, depth: int = 0):
        if len(candidates) >= max_candidates:
            return
        if depth > 8:
            return

        if isinstance(node, dict):
            obj_id = id(node)
            if obj_id in seen_object_ids:
                return
            seen_object_ids.add(obj_id)

            if looks_like_api_programme_record(node):
                name = extract_name_from_api_record(node)
                url = extract_url_from_api_record(node, seed_url)
                level = extract_level_from_api_record(node)

                if not url:
                    for value in node.values():
                        if isinstance(value, (dict, list)):
                            walk(value, depth + 1)
                    return

                confidence, reasons, candidate_kind, route_kind = score_programme_candidate(
                    name=name,
                    url=url,
                    source="api",
                    raw=node,
                )

                if (
                    candidate_kind in {"programme_detail", "programme_record_api"}
                    and confidence >= PROGRAMME_CANDIDATE_MIN_CONFIDENCE
                ):
                    sys_obj = node.get("sys") if isinstance(node.get("sys"), dict) else {}
                    candidates.append(CrawlProgrammeCandidate(
                        name=name,
                        url=url,
                        level=level,
                        source="api",
                        sourceUrl=source_api_url,
                        confidence=confidence,
                        reasons=reasons,
                        raw={
                            "contentTypeId": sys_obj.get("contentTypeId") or "",
                            "uri": sys_obj.get("uri") or "",
                        },
                        candidateKind=candidate_kind,
                        routeKind=route_kind,
                    ))

            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value, depth + 1)

        elif isinstance(node, list):
            for item in node:
                walk(item, depth + 1)

    walk(data)
    return candidates


def build_anchor_programme_candidates(
    filtered_links: list[dict],
    seed_url: str,
) -> list[CrawlProgrammeCandidate]:
    """
    Convert filtered crawl links into stricter programme candidates.

    This removes support/admissions/fees pages that may pass raw link scoring.
    """
    candidates: list[CrawlProgrammeCandidate] = []

    for link in filtered_links:
        raw_name = str(link.get("text") or "").strip()
        url = str(link.get("href") or "").strip()
        name = extract_course_title_from_card_text(raw_name, url) or raw_name
        name = clean_listing_metadata_from_candidate_name(name, raw_name, url)

        confidence, reasons, candidate_kind, route_kind = score_programme_candidate(
            name=name,
            url=url,
            source="anchor",
            raw={
                "linkScore": link.get("score"),
                "programmeContext": bool(link.get("programmeContext")),
                "rawText": raw_name[:500],
            },
        )

        if candidate_kind not in {"programme_detail", "programme_record_api"}:
            continue

        if confidence < PROGRAMME_CANDIDATE_MIN_CONFIDENCE:
            continue

        level = merge_candidate_level(
            explicit_level=normalise_level(name + " " + url),
            title=name,
            candidate_url=url,
            source_url=seed_url,
            candidate_kind=candidate_kind,
            route_kind=route_kind,
        )

        candidates.append(CrawlProgrammeCandidate(
            name=name,
            url=url,
            level=level,
            source="anchor",
            sourceUrl=seed_url,
            confidence=confidence,
            reasons=reasons + [f"raw link score={link.get('score', 0)}"],
            raw={
                "linkScore": link.get("score", 0),
                "programmeContext": bool(link.get("programmeContext")),
                "rawText": raw_name[:500],
            },
            candidateKind=candidate_kind,
            routeKind=route_kind,
        ))

    return candidates


def build_text_block_programme_candidates(
    text_blocks: list[CrawlProgrammeTextBlockDiagnostic],
    seed_url: str,
) -> list[CrawlProgrammeCandidate]:
    """
    Convert programme-like text blocks into candidates only when a nearby URL exists.

    Text without URL is not enough for Phase 2 crawling.
    """
    candidates: list[CrawlProgrammeCandidate] = []

    for block in text_blocks:
        raw_name = str(block.text or "").strip()
        url = str(block.nearbyHref or "").strip()

        if not url:
            continue

        name = extract_course_title_from_card_text(raw_name, url) or raw_name
        name = clean_listing_metadata_from_candidate_name(name, raw_name, url)

        if len(name) > 180:
            name = strip_course_title_metadata(name)[:180].strip()

        confidence, reasons, candidate_kind, route_kind = score_programme_candidate(
            name=name,
            url=url,
            source="text_block",
            raw={"blockScore": block.score},
        )

        if candidate_kind not in {"programme_detail", "programme_record_api"}:
            continue

        if confidence < PROGRAMME_CANDIDATE_MIN_CONFIDENCE:
            continue

        level = merge_candidate_level(
            explicit_level=normalise_level(name + " " + url),
            title=name,
            candidate_url=url,
            source_url=seed_url,
            candidate_kind=candidate_kind,
            route_kind=route_kind,
        )

        candidates.append(CrawlProgrammeCandidate(
            name=name,
            url=url,
            level=level,
            source="text_block",
            sourceUrl=seed_url,
            confidence=confidence,
            reasons=reasons + [f"text block score={block.score}"],
            raw={
                "tag": block.tag,
                "className": block.className,
                "id": block.id,
                "blockScore": block.score,
                "rawText": raw_name[:500],
            },
            candidateKind=candidate_kind,
            routeKind=route_kind,
        ))

    return candidates


def build_api_programme_candidates(
    captured_responses: list[dict],
    seed_url: str,
) -> list[CrawlProgrammeCandidate]:
    """
    Extract programme candidates from captured API JSON responses.

    This is the main Phase 1.2 addition for API-driven sites such as Heriot-Watt.
    """
    all_candidates: list[CrawlProgrammeCandidate] = []

    for cap in captured_responses:
        body = cap.get("body") or ""
        source_api_url = cap.get("url") or ""

        if not body:
            continue

        try:
            data = json.loads(body)
        except Exception:
            continue

        try:
            extracted = extract_programme_candidates_from_json(
                data=data,
                seed_url=seed_url,
                source_api_url=source_api_url,
            )
            all_candidates.extend(extracted)
        except Exception:
            continue

    return all_candidates


def deduplicate_programme_candidates(
    candidates: list[CrawlProgrammeCandidate],
) -> tuple[list[CrawlProgrammeCandidate], int]:
    """
    Deduplicate programme candidates from anchor/API/text sources.
    """
    result: list[CrawlProgrammeCandidate] = []
    seen_url: dict[str, int] = {}
    seen_name_level: dict[tuple[str, str], int] = {}
    removed = 0

    def candidate_key_name(c: CrawlProgrammeCandidate) -> tuple[str, str]:
        return (
            normalise_candidate_name(c.name),
            str(c.level or "").strip().lower(),
        )

    def candidate_has_media_url(c: CrawlProgrammeCandidate) -> bool:
        return bool(c.url and PROGRAMME_CANDIDATE_MEDIA_REJECT_PATTERNS.search(c.url))

    def candidate_has_programme_url(c: CrawlProgrammeCandidate) -> bool:
        raw = getattr(c, "raw", {}) or {}
        parent_context_programme_bearing = bool(
            isinstance(raw, dict)
            and (
                raw.get("programmeContext")
                or raw.get("parentContextProgrammeBearing")
                or is_programme_listing_context(str(raw.get("parentContext") or ""))
            )
        )
        return bool(
            c.url
            and (
                PROGRAMME_CANDIDATE_POSITIVE_URL_PATTERNS.search(c.url)
                or explicit_programme_detail_route_reason(c.name or "", c.url)
                or opaque_cms_programme_detail_match_reason(
                    c.name or "",
                    c.url,
                    parent_context_programme_bearing=parent_context_programme_bearing,
                )
            )
        )

    def is_better(new: CrawlProgrammeCandidate, old: CrawlProgrammeCandidate) -> bool:
        new_priority = programme_candidate_merge_priority(new)
        old_priority = programme_candidate_merge_priority(old)
        if new_priority != old_priority:
            return new_priority > old_priority
        if candidate_has_programme_url(new) and candidate_has_media_url(old):
            return True
        if candidate_has_media_url(new) and candidate_has_programme_url(old):
            return False
        if new.url and old.url:
            if candidate_has_media_url(old) and not candidate_has_media_url(new):
                return True
            if candidate_has_media_url(new) and not candidate_has_media_url(old):
                return False
        if new.url and not old.url:
            return True
        if new.confidence > old.confidence:
            return True
        if new.source == "api" and old.source != "api" and new.confidence >= old.confidence - 5:
            return True
        if len(new.reasons) > len(old.reasons) and new.confidence >= old.confidence:
            return True
        return False

    for cand in candidates:
        norm_url = candidate_dedupe_url_key(cand)
        name_key = candidate_key_name(cand)

        existing_idx = None

        if norm_url and norm_url in seen_url:
            existing_idx = seen_url[norm_url]
        elif not norm_url and name_key[0] and name_key in seen_name_level:
            existing_idx = seen_name_level[name_key]

        if existing_idx is not None:
            existing = result[existing_idx]
            merged_name = choose_cleaner_programme_name(
                candidate_preferred_programme_name(existing) or existing.name,
                candidate_preferred_programme_name(cand) or cand.name,
                cand.url or existing.url or existing.resolvedUrl,
            )

            if is_better(cand, existing):
                merged_reasons = []
                for reason in list(existing.reasons) + list(cand.reasons):
                    if reason and reason not in merged_reasons:
                        merged_reasons.append(reason)

                if merged_name and merged_name != cand.name:
                    merged_reasons.append("display name cleaned during candidate dedupe")
                    cand.name = merged_name
                cand.reasons = merged_reasons[:20]
                result[existing_idx] = cand

                if norm_url:
                    seen_url[norm_url] = existing_idx
                else:
                    seen_name_level[name_key] = existing_idx
            else:
                if merged_name and merged_name != existing.name:
                    existing.name = merged_name
                    if "display name cleaned during candidate dedupe" not in existing.reasons:
                        existing.reasons.append("display name cleaned during candidate dedupe")
                for reason in cand.reasons:
                    if reason and reason not in existing.reasons:
                        existing.reasons.append(reason)
                existing.reasons = existing.reasons[:20]

            removed += 1
            continue

        idx = len(result)
        result.append(cand)

        if norm_url:
            seen_url[norm_url] = idx
        elif name_key[0]:
            seen_name_level[name_key] = idx

    result.sort(key=programme_candidate_merge_priority, reverse=True)
    return result[:PROGRAMME_CANDIDATE_MAX_DEBUG], removed


def build_unified_programme_candidates(
    filtered_links: list[dict],
    captured_responses: list[dict],
    text_blocks: list[CrawlProgrammeTextBlockDiagnostic],
    seed_url: str,
) -> tuple[list[CrawlProgrammeCandidate], dict]:
    """
    Build unified programme candidates from anchors, captured APIs, and text blocks.
    """
    anchor_candidates = build_anchor_programme_candidates(filtered_links, seed_url)
    api_candidates = build_api_programme_candidates(captured_responses, seed_url)
    text_candidates = build_text_block_programme_candidates(text_blocks, seed_url)

    combined = anchor_candidates + api_candidates + text_candidates
    deduped, removed = deduplicate_programme_candidates(combined)

    stats = {
        "fromAnchors": len(anchor_candidates),
        "fromApis": len(api_candidates),
        "fromTextBlocks": len(text_candidates),
        "dedupedRemoved": removed,
    }

    return deduped, stats


def classify_source_kind(text: str, url: str) -> str:
    """
    Classify what kind of source page this may be.
    """
    joined = f"{text or ''} {url or ''}".lower()

    if any(x in joined for x in ["search/programme", "search/program", "course-search", "course finder", "find-a-course", "find a course"]):
        return "programme_search"

    if any(x in joined for x in ["/courses", "/course/", " courses", "course listing"]):
        return "course_listing"

    if any(x in joined for x in ["/programmes", "/programs", "programmes", "programs"]):
        return "programme_listing"

    if any(x in joined for x in ["/subjects", "subjects", "areas of study", "study areas"]):
        return "subject_listing"

    if any(x in joined for x in ["/undergraduate", "undergraduate"]):
        return "undergraduate_listing"

    if any(x in joined for x in ["/postgraduate", "postgraduate"]):
        return "postgraduate_listing"

    if any(x in joined for x in ["/school", "/schools", "/faculty", "/faculties", "/department", "/departments"]):
        return "faculty_school"

    if any(x in joined for x in ["catalogue", "catalog", "offre-de-formation", "formations", "diplome"]):
        return "catalogue"

    if any(x in joined for x in ["/study", "study"]):
        return "study_landing"

    return "unknown"


def score_source_page_link(text: str, href: str, seed_url: str) -> tuple[int, list[str], str]:
    """
    Score a link as a possible programme-bearing source page.

    This is different from programme candidate scoring. Source pages are listing,
    search, subject, school, faculty, or catalogue pages, not detail pages.
    """
    from urllib.parse import urlparse

    reasons: list[str] = []
    score = 0

    text_clean = " ".join(str(text or "").split()).strip()
    href_clean = str(href or "").strip()

    if not href_clean:
        return 0, ["empty href"], "unknown"

    try:
        seed_parsed = urlparse(seed_url)
        href_parsed = urlparse(href_clean)
    except Exception:
        return 0, ["unparseable URL"], "unknown"

    seed_domain = seed_parsed.netloc.replace("www.", "").lower()
    href_domain = href_parsed.netloc.replace("www.", "").lower()

    if href_domain and seed_domain and href_domain != seed_domain:
        return 0, [f"external domain: {href_domain}"], "unknown"

    if SOURCE_PAGE_REJECT_URL_RE.search(href_clean):
        return 0, ["source reject URL pattern"], "unknown"

    if normalise_crawl_url(href_clean) == normalise_crawl_url(seed_url):
        return 0, ["same as seed URL"], "unknown"

    joined = f"{text_clean} {href_clean}"
    source_kind = classify_source_kind(text_clean, href_clean)

    if SOURCE_PAGE_POSITIVE_URL_RE.search(href_clean):
        score += 35
        reasons.append("positive source URL pattern")

    if SOURCE_PAGE_POSITIVE_TEXT_RE.search(text_clean):
        score += 25
        reasons.append("positive source link text")

    if source_kind != "unknown":
        score += 15
        reasons.append(f"source kind={source_kind}")

    path_segments = [s for s in href_parsed.path.split("/") if s]
    if 1 <= len(path_segments) <= 3:
        score += 10
        reasons.append("shallow source-like path")

    if source_kind in {"programme_search", "catalogue"}:
        score += 20
        reasons.append("high-value search/catalogue source")

    if source_kind in {"subject_listing", "faculty_school", "study_landing"}:
        score += 5
        reasons.append("possible intermediate discovery page")

    if SOURCE_PAGE_WEAK_SUPPORT_RE.search(joined):
        score -= 25
        reasons.append("support/enrichment page, not primary programme source")

    detail_degree_signal = (
        bool(CRAWL_DEGREE_IN_TEXT.search(text_clean))
        or bool(re.search(r"-(ba|bsc|beng|meng|ma|msc|mba|llm|phd|hnd|hnc|pgdip|pgcert)(/|$)", href_clean.lower()))
    )

    if PROGRAMME_CANDIDATE_POSITIVE_URL_PATTERNS.search(href_clean) and detail_degree_signal:
        score -= 45
        reasons.append("likely individual programme detail, not source page")
    elif PROGRAMME_CANDIDATE_POSITIVE_URL_PATTERNS.search(href_clean) and len(path_segments) >= 3:
        score -= 15
        reasons.append("may be individual programme detail, not source page")

    score = max(0, min(100, score))
    return score, reasons, source_kind


async def collect_source_page_candidates_from_page(
    page,
    seed_url: str,
    max_source_links: int,
) -> list[CrawlSourcePageCandidate]:
    """
    Collect and score internal links from the rendered seed page as possible source pages.

    Does not navigate.
    Does not call OpenRouter.
    """
    try:
        raw_links = await page.eval_on_selector_all(
            "a",
            """
            els => els.map(a => ({
                text:  (a.innerText || a.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 250),
                href:  a.href || '',
                title: a.title || '',
                aria:  a.getAttribute('aria-label') || ''
            })).filter(x => x.href && x.href.startsWith('http'))
            """
        )
    except Exception:
        raw_links = []

    seen = set()
    candidates: list[CrawlSourcePageCandidate] = []

    for raw in raw_links[: max_source_links * 3]:
        text = (raw.get("text") or raw.get("title") or raw.get("aria") or "").strip()
        href = (raw.get("href") or "").strip()

        if not href:
            continue

        norm = normalise_crawl_url(href)
        if norm in seen:
            continue
        seen.add(norm)

        score, reasons, source_kind = score_source_page_link(text, href, seed_url)

        if score < SOURCE_PAGE_MIN_SCORE:
            continue

        candidates.append(CrawlSourcePageCandidate(
            url=href,
            text=text,
            pageTypeHint="source_candidate",
            sourceKind=source_kind,
            score=score,
            reasons=reasons,
            analysed=False,
        ))

    candidates.sort(key=lambda c: c.score, reverse=True)
    return candidates[:max_source_links]


def dedupe_source_page_candidates(
    candidates: list[CrawlSourcePageCandidate],
) -> list[CrawlSourcePageCandidate]:
    """
    Deduplicate source-page candidates by normalized URL.
    Keep highest score.
    """
    by_url: dict[str, CrawlSourcePageCandidate] = {}

    for cand in candidates:
        key = normalise_crawl_url(cand.url)
        if not key:
            continue

        existing = by_url.get(key)
        if existing is None or cand.score > existing.score:
            by_url[key] = cand
        elif existing:
            for reason in cand.reasons:
                if reason not in existing.reasons:
                    existing.reasons.append(reason)
            existing.reasons = existing.reasons[:20]

    result = list(by_url.values())
    result.sort(key=lambda c: c.score, reverse=True)
    return result


async def collect_all_internal_links_for_classification(page, seed_url: str, limit: int = 500) -> list[dict]:
    """
    Collect broad internal links for route classification into programme/source/support buckets.
    """
    try:
        raw_links = await page.eval_on_selector_all(
            "a",
            """
            els => els.map(a => ({
                text:  (a.innerText || a.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 250),
                href:  a.href || '',
                title: a.title || '',
                aria:  a.getAttribute('aria-label') || ''
            })).filter(x => x.href && x.href.startsWith('http'))
            """
        )
    except Exception:
        raw_links = []

    seed_domain = urlparse(seed_url).netloc.replace("www.", "").lower()
    seen = set()
    out = []

    for raw in raw_links:
        href = (raw.get("href") or "").strip()
        text = (raw.get("text") or raw.get("title") or raw.get("aria") or "").strip()

        if not href:
            continue

        domain = urlparse(href).netloc.replace("www.", "").lower()
        if domain and seed_domain and domain != seed_domain:
            continue

        norm = normalise_crawl_url(href)
        if norm in seen:
            continue
        seen.add(norm)

        out.append({"text": text, "href": href})

        if len(out) >= limit:
            break

    return out


def build_next_source_candidate_from_link(
    text: str,
    url: str,
    source_url: str,
    discovered_from: str = "seed",
) -> Optional[CrawlNextSourceCandidate]:
    """
    Convert a classified source/listing/search/subject link into a next-source candidate.
    """
    candidate_kind, route_kind, route_reasons = classify_route_kind(
        text=text,
        url=url,
        raw={},
        source="anchor",
    )

    if candidate_kind != "source_page":
        return None

    score, source_reasons, source_kind = score_source_page_link(
        text=text,
        href=url,
        seed_url=source_url,
    )

    if score < 15:
        return None

    return CrawlNextSourceCandidate(
        url=url,
        text=text,
        sourceKind=route_kind if route_kind != "unknown" else source_kind,
        score=score,
        reasons=list(dict.fromkeys(route_reasons + source_reasons))[:20],
        sourceUrl=source_url,
        discoveredFrom=discovered_from,
    )


def dedupe_next_source_candidates(
    candidates: list[CrawlNextSourceCandidate],
) -> list[CrawlNextSourceCandidate]:
    by_url: dict[str, CrawlNextSourceCandidate] = {}

    for cand in candidates:
        key = normalise_crawl_url(cand.url)
        if not key:
            continue

        existing = by_url.get(key)
        if existing is None or cand.score > existing.score:
            by_url[key] = cand
        else:
            for reason in cand.reasons:
                if reason not in existing.reasons:
                    existing.reasons.append(reason)
            existing.reasons = existing.reasons[:20]

    result = list(by_url.values())
    result.sort(key=lambda c: c.score, reverse=True)
    return result


def classify_support_kind(text: str, url: str) -> str:
    joined = f"{text or ''} {url or ''}".lower()

    if "english" in joined and "language" in joined:
        return "english_requirements"
    if "entry" in joined and "requirement" in joined:
        return "entry_requirements"
    if "scholarship" in joined:
        return "scholarships"
    if "fee" in joined or "tuition" in joined or "living-cost" in joined:
        return "fees"
    if "funding" in joined or "finance" in joined:
        return "funding"
    if "apply" in joined or "admission" in joined:
        return "admissions"

    return "unknown"


def build_support_source_candidate_from_link(
    text: str,
    url: str,
    source_url: str,
) -> Optional[CrawlSupportSourceCandidate]:
    candidate_kind, _route_kind, reasons = classify_route_kind(
        text=text,
        url=url,
        raw={},
        source="anchor",
    )

    if candidate_kind != "support_enrichment":
        return None

    support_kind = classify_support_kind(text, url)

    score = 50
    if support_kind != "unknown":
        score += 20

    return CrawlSupportSourceCandidate(
        url=url,
        text=text,
        supportKind=support_kind,
        score=min(100, score),
        reasons=reasons,
        sourceUrl=source_url,
    )


def dedupe_support_source_candidates(
    candidates: list[CrawlSupportSourceCandidate],
) -> list[CrawlSupportSourceCandidate]:
    by_url: dict[str, CrawlSupportSourceCandidate] = {}

    for cand in candidates:
        key = normalise_crawl_url(cand.url)
        if not key:
            continue

        existing = by_url.get(key)
        if existing is None or cand.score > existing.score:
            by_url[key] = cand
        else:
            for reason in cand.reasons:
                if reason not in existing.reasons:
                    existing.reasons.append(reason)
            existing.reasons = existing.reasons[:20]

    result = list(by_url.values())
    result.sort(key=lambda c: c.score, reverse=True)
    return result


def source_kind_priority(kind: str, url: str = "") -> int:
    joined = f"{kind or ''} {url or ''}".lower()

    if "search" in joined or "finder" in joined or "catalog" in joined or "catalogue" in joined:
        return 100
    if "course" in joined or "programme" in joined or "program" in joined:
        return 90
    if re.search(r"/subjects?/?$", url, re.IGNORECASE) or re.search(r"/study/subjects?/?$", url, re.IGNORECASE):
        return 85
    if re.search(r"/subjects?/[^?#]+/?$", url, re.IGNORECASE) or re.search(r"/study/subjects?/[^?#]+/?$", url, re.IGNORECASE):
        return 80
    if "undergraduate" in joined or "postgraduate" in joined:
        return 70
    if "faculty" in joined or "school" in joined or "department" in joined:
        return 60
    if "study" in joined:
        return 50
    return 10


def score_next_source_for_expansion(
    candidate: CrawlNextSourceCandidate,
    seed_url: str,
    already_analysed_urls: set[str],
) -> tuple[int, list[str]]:
    """
    Score a next-source candidate for second-hop expansion.

    This is source expansion scoring, not programme candidate scoring.
    """
    del seed_url

    score = int(candidate.score or 0)
    reasons = list(candidate.reasons or [])

    url = candidate.url or ""
    text = candidate.text or ""
    source_kind = (candidate.sourceKind or "").lower()
    joined = f"{text} {url}".lower()
    norm_url = normalise_crawl_url(url)

    if not url:
        return 0, ["missing URL"]

    if norm_url in already_analysed_urls:
        return 0, ["already analysed"]

    try:
        candidate_kind, _classified_route_kind, classified_reasons = classify_route_kind(
            text=text,
            url=url,
            raw={},
            source="next_source",
        )
    except Exception:
        candidate_kind = "unknown"
        classified_reasons = []

    if candidate_kind in {"reject", "support_enrichment", "programme_detail", "programme_record_api"}:
        return 0, [f"not expandable candidateKind={candidate_kind}"] + classified_reasons

    reasons.extend(classified_reasons)

    if "search" in source_kind or "search" in joined or "finder" in joined or "catalog" in joined or "catalogue" in joined:
        score += 35
        reasons.append("high priority search/catalogue source")

    if "subject" in source_kind or "/subjects" in joined or "/study/subjects" in joined:
        score += 25
        reasons.append("subject source likely leads to programme-bearing pages")

    if "undergraduate" in joined or "postgraduate" in joined:
        score += 20
        reasons.append("level source may expose programme listings")

    if re.search(r"/courses?/?$|/programmes?/?$|/programs?/?$|find-a-course|course-finder|course-search", url, re.IGNORECASE):
        score += 35
        reasons.append("course/programme listing route")

    if "faculty" in source_kind or "school" in source_kind or "department" in source_kind:
        score += 10
        reasons.append("faculty/school source")

    try:
        parsed = urlparse(url)
        segments = [s for s in parsed.path.split("/") if s]
        if 1 <= len(segments) <= 3:
            score += 10
            reasons.append("shallow expandable path")
        elif len(segments) > 5:
            score -= 20
            reasons.append("deep path less likely as broad source")
    except Exception:
        pass

    if re.search(
        r"/(about|news|blog|events|contact|privacy|terms|cookies|student-life|student-support|accommodation|visit-us|open-days|fees|funding|scholarships?|international-students|countries|alumni|jobs|careers)",
        url,
        re.IGNORECASE,
    ):
        score -= 50
        reasons.append("support/institutional route not suitable for expansion")

    score = max(0, min(100, score))
    return score, list(dict.fromkeys(reasons))[:20]


def rank_next_sources_for_expansion(
    candidates: list[CrawlNextSourceCandidate],
    seed_url: str,
    already_analysed_urls: set[str],
    limit: int,
) -> list[CrawlNextSourceCandidate]:
    """
    Rank next-source candidates for controlled second-hop expansion.
    """
    ranked: list[CrawlNextSourceCandidate] = []

    for cand in candidates:
        score, reasons = score_next_source_for_expansion(
            candidate=cand,
            seed_url=seed_url,
            already_analysed_urls=already_analysed_urls,
        )

        if score <= 0:
            continue

        updated = CrawlNextSourceCandidate(
            url=cand.url,
            text=cand.text,
            sourceKind=cand.sourceKind,
            score=score,
            reasons=reasons,
            sourceUrl=cand.sourceUrl,
            discoveredFrom=cand.discoveredFrom,
        )
        ranked.append(updated)

    ranked = dedupe_next_source_candidates(ranked)
    ranked.sort(
        key=lambda c: (
            source_kind_priority(c.sourceKind, c.url),
            c.score,
        ),
        reverse=True,
    )
    return ranked[:limit]


async def analyse_source_page_for_candidates(
    browser_context,
    source_candidate: CrawlSourcePageCandidate,
    seed_url: str,
    warnings: list[str],
    debug_api_listing_candidates: Optional[list[CrawlApiListingCandidateDiagnostic]] = None,
    api_listing_metrics: Optional[dict] = None,
    request: Optional[CrawlRequest] = None,
    runtime: Optional[CrawlRuntimeBudget] = None,
    debug_search_api_replay: Optional[list[CrawlSearchApiReplayDiagnostic]] = None,
    search_api_replay_metrics: Optional[dict] = None,
) -> tuple[
    CrawlSourcePageCandidate,
    list[CrawlProgrammeCandidate],
    list[CrawlNextSourceCandidate],
    list[CrawlSupportSourceCandidate],
]:
    """
    Render a discovered source page and run lightweight Phase 1.2 candidate discovery on it.

    This function analyses only the source page itself.
    It does not visit programme detail pages.
    It does not call OpenRouter.
    """
    page = None
    source_warnings: list[str] = []
    programme_candidates: list[CrawlProgrammeCandidate] = []
    next_source_candidates: list[CrawlNextSourceCandidate] = []
    support_source_candidates: list[CrawlSupportSourceCandidate] = []
    debug_api_listing_candidates = debug_api_listing_candidates if debug_api_listing_candidates is not None else []
    api_listing_metrics = api_listing_metrics if api_listing_metrics is not None else {}
    debug_search_api_replay = debug_search_api_replay if debug_search_api_replay is not None else []
    search_api_replay_metrics = search_api_replay_metrics if search_api_replay_metrics is not None else {}

    try:
        page = await browser_context.new_page()
        if not source_candidate.analysisWave:
            source_candidate.analysisWave = 1

        await page.route(
            "**/*.{png,jpg,jpeg,gif,webp,svg,woff,woff2,ttf,otf,mp4,mp3,pdf}",
            lambda route: route.abort(),
        )

        captured_responses: list[dict] = []

        async def on_source_response(response):
            if len(captured_responses) >= MAX_CAPTURED_RESPONSES:
                return
            try:
                resp_url = response.url
                content_type = response.headers.get("content-type", "")

                if not should_capture_response(resp_url, content_type):
                    return

                if response.status < 200 or response.status >= 300:
                    return

                body = await response.text()

                if not body or len(body) < 50:
                    return

                parsed_json = safe_parse_json_text(body)

                captured_responses.append({
                    "url": resp_url,
                    "status": response.status,
                    "contentType": content_type,
                    "body": body[:MAX_RESPONSE_BODY_CHARS],
                    "json": parsed_json,
                })
            except Exception:
                pass

        page.on("response", on_source_response)

        await page.goto(
            source_candidate.url,
            timeout=NAVIGATION_TIMEOUT_MS,
            wait_until="domcontentloaded",
        )

        try:
            await page.wait_for_load_state(
                "networkidle",
                timeout=NETWORK_IDLE_TIMEOUT_MS,
            )
        except PlaywrightTimeoutError:
            source_warnings.append("networkidle timed out on discovered source page; continuing.")

        try:
            await dismiss_cookie_banners(page)
        except Exception as e:
            source_warnings.append(f"Cookie dismissal skipped/failed: {str(e)[:100]}")

        try:
            await auto_scroll(page, max_scrolls=8, delay_ms=POST_SCROLL_WAIT_MS)
        except Exception as e:
            source_warnings.append(f"Auto-scroll skipped/failed: {str(e)[:100]}")

        try:
            await click_load_more_buttons(page, max_clicks=3, warnings=source_warnings)
        except NameError:
            pass
        except Exception as e:
            source_warnings.append(f"Load-more skipped/failed: {str(e)[:100]}")

        try:
            try:
                await expand_details_and_tabs(
                    page,
                    max_clicks=10,
                    warnings=source_warnings,
                    preserve_url=True,
                )
            except TypeError:
                await expand_details_and_tabs(
                    page,
                    max_clicks=10,
                    warnings=source_warnings,
                )
        except NameError:
            pass
        except Exception as e:
            source_warnings.append(f"Accordion/tab expansion skipped/failed: {str(e)[:100]}")

        try:
            await asyncio.sleep(POST_LOAD_WAIT_MS / 1000)
        except Exception:
            pass

        filtered_links, _rejected_links, _diagnostics = await collect_and_filter_programme_links(
            page=page,
            seed_url=source_candidate.url,
            max_pages=CRAWL_HARD_MAX_PAGES,
        )

        programme_text_blocks = await collect_programme_text_blocks(page)

        programme_candidates, candidate_stats = build_unified_programme_candidates(
            filtered_links=filtered_links,
            captured_responses=captured_responses,
            text_blocks=programme_text_blocks,
            seed_url=source_candidate.url,
        )

        api_listing_start_ms = time.time() * 1000
        api_listing_candidates: list[CrawlProgrammeCandidate] = []
        embedded_state_candidates: list[CrawlProgrammeCandidate] = []
        api_listing_records_scanned = 0
        api_listing_records_rejected = 0
        api_listing_sources_scanned = 0
        api_listing_strong_sources_scanned = 0

        for cap in captured_responses:
            body = cap.get("body") or ""
            source_api_url = cap.get("url") or source_candidate.url
            content_type = cap.get("contentType") or ""
            json_obj = cap.get("json")
            if json_obj is None:
                json_obj = safe_parse_json_text(body)
            if json_obj is None:
                continue

            api_listing_sources_scanned += 1
            try:
                _score_val, has_strong = score_captured_body(source_api_url, body, content_type)
            except Exception:
                has_strong = False
            if has_strong:
                api_listing_strong_sources_scanned += 1

            extracted, scanned, rejected = extract_programme_candidates_from_api_json(
                json_obj=json_obj,
                source_url=source_api_url,
                seed_url=seed_url,
                debug_api_listing_candidates=debug_api_listing_candidates,
            )
            api_listing_candidates.extend(extracted)
            api_listing_records_scanned += scanned
            api_listing_records_rejected += rejected

        try:
            embedded_objects = await collect_embedded_state_objects_for_api_listing(page)
        except Exception as e:
            embedded_objects = []
            source_warnings.append(f"Embedded state extraction skipped/failed: {str(e)[:100]}")

        for obj in embedded_objects:
            extracted, scanned, rejected = extract_programme_candidates_from_api_json(
                json_obj=obj,
                source_url=source_candidate.url,
                seed_url=seed_url,
                debug_api_listing_candidates=debug_api_listing_candidates,
            )
            embedded_state_candidates.extend(extracted)
            api_listing_records_scanned += scanned
            api_listing_records_rejected += rejected

        if api_listing_candidates or embedded_state_candidates:
            programme_candidates.extend(api_listing_candidates)
            programme_candidates.extend(embedded_state_candidates)
            programme_candidates, _api_listing_removed = deduplicate_programme_candidates(programme_candidates)

        api_listing_elapsed_ms = int(time.time() * 1000 - api_listing_start_ms)

        source_candidate.apiListingExtractionAttempted = bool(captured_responses or embedded_objects)
        source_candidate.discoveredApiListingCandidateCount = len(api_listing_candidates) + len(embedded_state_candidates)
        if source_candidate.apiListingExtractionAttempted and not (api_listing_candidates or embedded_state_candidates):
            source_candidate.apiListingExtractionWarnings.append(
                "API/listing extraction scanned captured JSON or embedded state but found no programme candidates."
            )

        api_listing_metrics["attempted"] = bool(api_listing_metrics.get("attempted")) or source_candidate.apiListingExtractionAttempted
        api_listing_metrics["candidateCount"] = int(api_listing_metrics.get("candidateCount", 0)) + len(api_listing_candidates) + len(embedded_state_candidates)
        api_listing_metrics["recordsScanned"] = int(api_listing_metrics.get("recordsScanned", 0)) + api_listing_records_scanned
        api_listing_metrics["recordsRejected"] = int(api_listing_metrics.get("recordsRejected", 0)) + api_listing_records_rejected
        api_listing_metrics["sourcesScanned"] = int(api_listing_metrics.get("sourcesScanned", 0)) + api_listing_sources_scanned
        api_listing_metrics["strongSourcesScanned"] = int(api_listing_metrics.get("strongSourcesScanned", 0)) + api_listing_strong_sources_scanned
        api_listing_metrics["embeddedStateCandidateCount"] = int(api_listing_metrics.get("embeddedStateCandidateCount", 0)) + len(embedded_state_candidates)
        api_listing_metrics["capturedApiCandidateCount"] = int(api_listing_metrics.get("capturedApiCandidateCount", 0)) + len(api_listing_candidates)
        api_listing_metrics["listingStateCandidateCount"] = int(api_listing_metrics.get("listingStateCandidateCount", 0)) + len(embedded_state_candidates)
        api_listing_metrics["elapsedMs"] = int(api_listing_metrics.get("elapsedMs", 0)) + api_listing_elapsed_ms

        search_replay_candidates: list[CrawlProgrammeCandidate] = []
        search_replay_start_ms = time.time() * 1000
        search_replay_context = bool(
            request
            and getattr(request, "replay_search_apis", True)
            and source_page_is_programme_search_context(
                source_candidate.url,
                source_candidate.sourceKind,
                source_candidate.text,
            )
        )

        if request and getattr(request, "replay_search_apis", True):
            search_api_replay_metrics["enabled"] = True

        if search_replay_context:
            templates: list[dict] = []
            seen_templates: set[str] = set()

            def add_templates(new_templates: list[dict]):
                for template in new_templates or []:
                    template_url = template.get("templateUrl") or ""
                    discovered_from = template.get("discoveredFrom") or ""
                    key = normalise_crawl_url(template_url)
                    if not template_url or key in seen_templates:
                        continue
                    seen_templates.add(key)
                    templates.append({
                        "templateUrl": template_url,
                        "discoveredFrom": discovered_from,
                    })

            add_templates(
                extract_search_api_templates_from_urls(
                    [cap.get("url") or "" for cap in captured_responses],
                    source_page_url=source_candidate.url,
                    discovered_from="captured_api",
                )
            )
            add_templates(
                extract_search_api_templates_from_urls(
                    [source_candidate.url],
                    source_page_url=source_candidate.url,
                    discovered_from="page_url",
                )
            )

            embedded_search_urls: list[str] = []
            for obj in embedded_objects:
                embedded_search_urls.extend(
                    collect_search_api_url_strings_from_json(
                        obj,
                        source_page_url=source_candidate.url,
                    )
                )
            add_templates(
                extract_search_api_templates_from_urls(
                    embedded_search_urls,
                    source_page_url=source_candidate.url,
                    discovered_from="embedded_state",
                )
            )

            if (
                getattr(request, "inspect_listing_scripts_for_search_apis", True)
                and not (runtime and runtime.discovery_budget_exhausted())
            ):
                try:
                    script_templates = await inspect_listing_scripts_for_search_api_templates(
                        page=page,
                        source_page_url=source_candidate.url,
                        request=request,
                        debug_search_api_replay=debug_search_api_replay,
                    )
                    add_templates(script_templates)
                except Exception as e:
                    source_warnings.append(f"Search API script inspection skipped/failed: {str(e)[:100]}")
            elif runtime and runtime.discovery_budget_exhausted():
                source_warnings.append("Search API script inspection skipped because discovery runtime budget was exhausted.")

            search_api_replay_metrics["templatesDiscovered"] = int(search_api_replay_metrics.get("templatesDiscovered", 0)) + len(templates)

            for template in templates:
                append_search_api_replay_debug(
                    debug_search_api_replay,
                    source_page_url=source_candidate.url,
                    discovered_from=template.get("discoveredFrom") or "",
                    template_url=template.get("templateUrl") or "",
                    status="discovered",
                )

            replay_url_items: list[tuple[str, dict]] = []
            for template in templates:
                derived_urls = derive_programme_search_api_replay_urls(
                    template_url=template.get("templateUrl") or "",
                    source_page_url=source_candidate.url,
                    request=request,
                    source_kind=source_candidate.sourceKind,
                    source_text=source_candidate.text,
                )
                for replay_url in derived_urls:
                    replay_url_items.append((replay_url, template))

            replay_urls = dedupe_and_rank_search_api_replay_urls(
                replay_items=replay_url_items,
                source_candidate=source_candidate,
                limit=int(getattr(request, "max_replayed_search_api_urls", 0) or 0),
            )

            source_candidate.searchApiReplayAttempted = bool(templates or replay_urls)
            source_replayed_url_count = 0
            if templates and not replay_urls:
                source_candidate.searchApiReplayWarnings.append("Search API templates were discovered but no replay URLs were derived under the configured cap.")
                for template in templates:
                    append_search_api_replay_debug(
                        debug_search_api_replay,
                        source_page_url=source_candidate.url,
                        discovered_from=template.get("discoveredFrom") or "",
                        template_url=template.get("templateUrl") or "",
                        status="skipped",
                        reason="no replay URLs derived under configured cap",
                    )

            if replay_urls:
                search_api_replay_metrics["attempted"] = True

            captured_replay_json_by_key: dict[str, tuple[object, int]] = {}
            for cap in captured_responses:
                cap_url = cap.get("url") or ""
                cap_json = cap.get("json")
                if cap_json is None:
                    cap_json = safe_parse_json_text(cap.get("body") or "")
                if cap_json is None or not looks_like_search_api_url(cap_url):
                    continue
                captured_replay_json_by_key[normalise_search_api_replay_url_key(cap_url)] = (
                    cap_json,
                    int(cap.get("status", 200) or 200),
                )

            for replay_url, template in replay_urls:
                if runtime and runtime.discovery_budget_exhausted():
                    source_warnings.append("Stopped search API replay early because discovery runtime budget was exhausted.")
                    append_search_api_replay_debug(
                        debug_search_api_replay,
                        source_page_url=source_candidate.url,
                        discovered_from=template.get("discoveredFrom") or "",
                        template_url=template.get("templateUrl") or "",
                        replay_url=replay_url,
                        status="skipped",
                        reason="discovery runtime budget exhausted",
                    )
                    break

                search_api_replay_metrics["urlsReplayed"] = int(search_api_replay_metrics.get("urlsReplayed", 0)) + 1
                source_replayed_url_count += 1
                replay_key = normalise_search_api_replay_url_key(replay_url)
                cached_replay_json = captured_replay_json_by_key.get(replay_key)
                if cached_replay_json is not None:
                    json_obj, http_status = cached_replay_json
                    reason = "parsed JSON response from captured replay-equivalent API"
                else:
                    json_obj, http_status, reason = await replay_search_api_url(
                        replay_url=replay_url,
                        source_page_url=source_candidate.url,
                    )

                if json_obj is None:
                    search_api_replay_metrics["failed"] = int(search_api_replay_metrics.get("failed", 0)) + 1
                    append_search_api_replay_debug(
                        debug_search_api_replay,
                        source_page_url=source_candidate.url,
                        discovered_from=template.get("discoveredFrom") or "",
                        template_url=template.get("templateUrl") or "",
                        replay_url=replay_url,
                        status="failed",
                        http_status=http_status,
                        reason=reason,
                    )
                    continue

                extracted, scanned, rejected = extract_programme_candidates_from_api_json(
                    json_obj=json_obj,
                    source_url=replay_url,
                    seed_url=seed_url,
                    debug_api_listing_candidates=debug_api_listing_candidates,
                )
                search_replay_candidates.extend(extracted)
                search_api_replay_metrics["succeeded"] = int(search_api_replay_metrics.get("succeeded", 0)) + 1
                search_api_replay_metrics["candidateCount"] = int(search_api_replay_metrics.get("candidateCount", 0)) + len(extracted)
                search_api_replay_metrics["recordsScanned"] = int(search_api_replay_metrics.get("recordsScanned", 0)) + scanned
                search_api_replay_metrics["recordsRejected"] = int(search_api_replay_metrics.get("recordsRejected", 0)) + rejected
                append_search_api_replay_debug(
                    debug_search_api_replay,
                    source_page_url=source_candidate.url,
                    discovered_from=template.get("discoveredFrom") or "",
                    template_url=template.get("templateUrl") or "",
                    replay_url=replay_url,
                    status="replayed",
                    http_status=http_status,
                    candidate_count=len(extracted),
                    records_scanned=scanned,
                    records_rejected=rejected,
                    reason=reason or "parsed JSON response",
                )

            if search_replay_candidates:
                programme_candidates.extend(search_replay_candidates)
                programme_candidates, _search_replay_removed = deduplicate_programme_candidates(programme_candidates)
                source_candidate.searchApiReplayCandidateCount = len(search_replay_candidates)
                if "search API replay yielded programme candidates" not in source_candidate.reasons:
                    source_candidate.reasons.append("search API replay yielded programme candidates")
            elif source_candidate.searchApiReplayAttempted and replay_urls:
                source_candidate.searchApiReplayWarnings.append("Search API replay completed but found no programme candidates.")

            source_candidate.searchApiReplayUrlCount = source_replayed_url_count
            search_api_replay_metrics["elapsedMs"] = int(search_api_replay_metrics.get("elapsedMs", 0)) + int(time.time() * 1000 - search_replay_start_ms)

        broad_links = await collect_all_internal_links_for_classification(
            page=page,
            seed_url=source_candidate.url,
            limit=500,
        )

        for link in broad_links:
            text = link.get("text", "")
            href = link.get("href", "")

            nxt = build_next_source_candidate_from_link(
                text=text,
                url=href,
                source_url=source_candidate.url,
                discovered_from="analysed_source",
            )
            if nxt:
                next_source_candidates.append(nxt)

            sup = build_support_source_candidate_from_link(
                text=text,
                url=href,
                source_url=source_candidate.url,
            )
            if sup:
                support_source_candidates.append(sup)

        next_source_candidates = dedupe_next_source_candidates(next_source_candidates)
        support_source_candidates = dedupe_support_source_candidates(support_source_candidates)

        api_diags = build_crawl_api_diagnostics(
            captured_responses=captured_responses,
            seed_url=source_candidate.url,
        )

        source_discovery_mode = classify_crawl_discovery_mode(
            root_page_type=source_candidate.pageTypeHint or "",
            filtered_links=filtered_links,
            api_diags=api_diags,
            forms=[],
            inputs=[],
            buttons=[],
            embedded_json=[],
            text_blocks=programme_text_blocks,
            programme_candidates=programme_candidates,
        )

        source_candidate.analysed = True
        source_candidate.discoveredProgrammeCandidateCount = len(programme_candidates)
        source_candidate.discoveredAnchorCandidateCount = candidate_stats.get("fromAnchors", 0)
        source_candidate.discoveredApiCandidateCount = (
            candidate_stats.get("fromApis", 0)
            + len(api_listing_candidates)
            + len(search_replay_candidates)
        )
        source_candidate.discoveryMode = source_discovery_mode
        if search_replay_candidates:
            source_candidate.discoveryMode = "search_api_replay_programme_candidates_extracted"
        if (
            not search_replay_candidates
            and source_discovery_mode == "api_driven_listing_candidates_not_extracted"
            and programme_candidates
        ):
            source_candidate.discoveryMode = "api_listing_programme_candidates_extracted"
        source_candidate.warnings = source_warnings[:20]

        if len(programme_candidates) > 0:
            source_candidate.score = min(
                100,
                source_candidate.score + min(30, len(programme_candidates) * 2),
            )
            if "yielded programme candidates" not in source_candidate.reasons:
                source_candidate.reasons.append("yielded programme candidates")

        return source_candidate, programme_candidates, next_source_candidates, support_source_candidates

    except Exception as e:
        source_candidate.analysed = True
        source_candidate.warnings = source_warnings + [f"Source page analysis failed: {str(e)[:150]}"]
        return source_candidate, [], [], []

    finally:
        if page:
            try:
                await page.close()
            except Exception:
                pass


async def expand_next_source_candidates_once(
    context,
    seed_url: str,
    next_source_candidates: list[CrawlNextSourceCandidate],
    already_analysed_urls: set[str],
    request: CrawlRequest,
    warnings: list[str],
    runtime: Optional[CrawlRuntimeBudget] = None,
    debug_api_listing_candidates: Optional[list[CrawlApiListingCandidateDiagnostic]] = None,
    api_listing_metrics: Optional[dict] = None,
    debug_search_api_replay: Optional[list[CrawlSearchApiReplayDiagnostic]] = None,
    search_api_replay_metrics: Optional[dict] = None,
) -> tuple[
    list[CrawlSourcePageCandidate],
    list[CrawlProgrammeCandidate],
    list[CrawlNextSourceCandidate],
    list[CrawlSupportSourceCandidate],
]:
    """
    Controlled one-time second-hop expansion.

    This is still not Phase 2. It does not extract final programme fields and
    does not call OpenRouter.
    """
    analysed_source_pages: list[CrawlSourcePageCandidate] = []
    discovered_programme_candidates: list[CrawlProgrammeCandidate] = []
    discovered_next_sources: list[CrawlNextSourceCandidate] = []
    discovered_support_sources: list[CrawlSupportSourceCandidate] = []

    remaining_budget = max(0, int(request.max_total_source_pages) - len(already_analysed_urls))
    expansion_limit = min(
        int(request.max_source_expansion_pages),
        remaining_budget,
    )

    if expansion_limit <= 0:
        warnings.append("Second-hop source expansion skipped because source analysis budget was exhausted.")
        return analysed_source_pages, discovered_programme_candidates, discovered_next_sources, discovered_support_sources

    if runtime and runtime.discovery_budget_exhausted():
        warnings.append("Second-hop source expansion skipped because discovery runtime budget was exhausted.")
        return analysed_source_pages, discovered_programme_candidates, discovered_next_sources, discovered_support_sources

    ranked = rank_next_sources_for_expansion(
        candidates=next_source_candidates,
        seed_url=seed_url,
        already_analysed_urls=already_analysed_urls,
        limit=expansion_limit,
    )

    for nxt in ranked:
        if runtime and runtime.discovery_budget_exhausted():
            warnings.append("Stopped source expansion early due to discovery runtime budget.")
            break

        norm = normalise_crawl_url(nxt.url)
        if norm in already_analysed_urls:
            continue

        source_candidate = CrawlSourcePageCandidate(
            url=nxt.url,
            text=nxt.text,
            pageTypeHint="next_source_expansion",
            sourceKind=nxt.sourceKind,
            score=nxt.score,
            reasons=nxt.reasons + ["selected for second-hop expansion"],
            analysed=False,
            analysisWave=2,
        )

        analysed_source, programmes, next_sources, support_sources = await analyse_source_page_for_candidates(
            browser_context=context,
            source_candidate=source_candidate,
            seed_url=seed_url,
            warnings=warnings,
            debug_api_listing_candidates=debug_api_listing_candidates,
            api_listing_metrics=api_listing_metrics,
            request=request,
            runtime=runtime,
            debug_search_api_replay=debug_search_api_replay,
            search_api_replay_metrics=search_api_replay_metrics,
        )

        already_analysed_urls.add(norm)

        analysed_source_pages.append(analysed_source)
        discovered_programme_candidates.extend(programmes)
        discovered_next_sources.extend(next_sources)
        discovered_support_sources.extend(support_sources)

    discovered_next_sources = dedupe_next_source_candidates(discovered_next_sources)
    discovered_support_sources = dedupe_support_source_candidates(discovered_support_sources)

    return (
        analysed_source_pages,
        discovered_programme_candidates,
        discovered_next_sources,
        discovered_support_sources,
    )


async def run_source_discovery(
    context,
    seed_page,
    seed_url: str,
    existing_seed_candidates: list[CrawlProgrammeCandidate],
    request: CrawlRequest,
    warnings: list[str],
    runtime: Optional[CrawlRuntimeBudget] = None,
    debug_api_listing_candidates: Optional[list[CrawlApiListingCandidateDiagnostic]] = None,
    api_listing_metrics: Optional[dict] = None,
    debug_search_api_replay: Optional[list[CrawlSearchApiReplayDiagnostic]] = None,
    search_api_replay_metrics: Optional[dict] = None,
) -> tuple[
    CrawlSourceDiscoverySummary,
    list[CrawlSourcePageCandidate],
    list[CrawlProgrammeCandidate],
    list[CrawlNextSourceCandidate],
    list[CrawlSupportSourceCandidate],
]:
    """
    Phase 1.3 source discovery coordinator.

    Uses the already-rendered seed page to discover likely source pages.
    Optionally analyses top source pages and merges discovered programme candidates.

    Does not call OpenRouter.
    Does not visit programme detail pages for extraction.
    """
    summary = CrawlSourceDiscoverySummary(
        enabled=True,
        seedProgrammeCandidateCount=len(existing_seed_candidates),
        seedLooksProgrammeBearing=len(existing_seed_candidates) >= 3,
        sourceExpansionEnabled=bool(getattr(request, "expand_next_sources", True)),
    )

    if request.source_discovery_depth <= 0:
        return summary, [], [], [], []

    healthy_seed_count = count_healthy_seed_programme_candidates(
        existing_seed_candidates
    )
    if healthy_seed_count >= HEALTHY_SEED_PROGRAMME_CANDIDATE_THRESHOLD:
        warnings.append(
            "Source expansion stopped before rendering extra source pages because "
            f"{healthy_seed_count} strong seed/API programme candidates already "
            "satisfied the healthy-candidate threshold."
        )
        return summary, [], [], [], []

    if runtime and runtime.discovery_budget_exhausted():
        warnings.append("Source discovery skipped because discovery runtime budget was exhausted before source-page collection.")
        summary.totalAnalysedSourcePages = 0
        return summary, [], [], [], []

    source_candidates = await collect_source_page_candidates_from_page(
        page=seed_page,
        seed_url=seed_url,
        max_source_links=request.max_source_links,
    )

    source_candidates = dedupe_source_page_candidates(source_candidates)
    summary.sourceLinksScored = len(source_candidates)

    if len(existing_seed_candidates) >= 10:
        analyse_limit = min(2, request.max_source_pages)
    elif len(existing_seed_candidates) >= 3:
        analyse_limit = min(3, request.max_source_pages)
    else:
        analyse_limit = request.max_source_pages

    to_analyse = [
        c for c in source_candidates
        if c.score >= SOURCE_PAGE_ANALYSE_MIN_SCORE
    ][:analyse_limit]

    all_discovered_programme_candidates: list[CrawlProgrammeCandidate] = []
    all_next_source_candidates: list[CrawlNextSourceCandidate] = []
    all_support_source_candidates: list[CrawlSupportSourceCandidate] = []

    for source in to_analyse:
        if runtime and runtime.discovery_budget_exhausted():
            warnings.append("Stopped source-page analysis early due to discovery runtime budget.")
            break

        source.analysisWave = 1
        analysed_source, programme_candidates, next_sources, support_sources = await analyse_source_page_for_candidates(
            browser_context=context,
            source_candidate=source,
            seed_url=seed_url,
            warnings=warnings,
            debug_api_listing_candidates=debug_api_listing_candidates,
            api_listing_metrics=api_listing_metrics,
            request=request,
            runtime=runtime,
            debug_search_api_replay=debug_search_api_replay,
            search_api_replay_metrics=search_api_replay_metrics,
        )
        all_discovered_programme_candidates.extend(programme_candidates)
        all_next_source_candidates.extend(next_sources)
        all_support_source_candidates.extend(support_sources)

        for idx, existing in enumerate(source_candidates):
            if normalise_crawl_url(existing.url) == normalise_crawl_url(analysed_source.url):
                source_candidates[idx] = analysed_source
                break

    summary.sourcePagesAnalysed = len([
        s for s in source_candidates
        if s.analysed and s.analysisWave == 1
    ])

    source_candidates.sort(
        key=lambda s: (s.discoveredProgrammeCandidateCount, s.score),
        reverse=True,
    )

    all_next_source_candidates = dedupe_next_source_candidates(all_next_source_candidates)
    all_support_source_candidates = dedupe_support_source_candidates(all_support_source_candidates)

    already_analysed_urls = {normalise_crawl_url(seed_url)}
    for s in source_candidates:
        if s.analysed:
            already_analysed_urls.add(normalise_crawl_url(s.url))

    should_expand_second_wave = (
        bool(getattr(request, "expand_next_sources", True))
        and getattr(request, "source_discovery_depth", 1) >= 1
        and len(all_next_source_candidates) > 0
        and len(all_discovered_programme_candidates) == 0
        and len(existing_seed_candidates) == 0
        and not (runtime and runtime.discovery_budget_exhausted())
    )

    if should_expand_second_wave:
        summary.sourceExpansionEnabled = True

        (
            second_wave_sources,
            second_wave_programmes,
            second_wave_next_sources,
            second_wave_support_sources,
        ) = await expand_next_source_candidates_once(
            context=context,
            seed_url=seed_url,
            next_source_candidates=all_next_source_candidates,
            already_analysed_urls=already_analysed_urls,
            request=request,
            warnings=warnings,
            runtime=runtime,
            debug_api_listing_candidates=debug_api_listing_candidates,
            api_listing_metrics=api_listing_metrics,
            debug_search_api_replay=debug_search_api_replay,
            search_api_replay_metrics=search_api_replay_metrics,
        )

        summary.sourceExpansionDepthUsed = 2 if second_wave_sources else 1
        summary.secondWaveSourcePagesAnalysed = len(second_wave_sources)
        summary.totalAnalysedSourcePages = summary.sourcePagesAnalysed + len(second_wave_sources)

        all_discovered_programme_candidates.extend(second_wave_programmes)
        all_next_source_candidates.extend(second_wave_next_sources)
        all_support_source_candidates.extend(second_wave_support_sources)
        source_candidates.extend(second_wave_sources)

        if second_wave_sources:
            best_second = max(
                second_wave_sources,
                key=lambda s: (s.discoveredProgrammeCandidateCount, s.score),
            )
            summary.secondWaveBestSourceUrl = best_second.url
            summary.secondWaveBestCandidateCount = best_second.discoveredProgrammeCandidateCount
    else:
        summary.sourceExpansionEnabled = bool(getattr(request, "expand_next_sources", True))
        summary.sourceExpansionDepthUsed = 1 if summary.sourcePagesAnalysed else 0
        summary.totalAnalysedSourcePages = summary.sourcePagesAnalysed

    all_discovered_programme_candidates, _removed = deduplicate_programme_candidates(all_discovered_programme_candidates)
    all_next_source_candidates = dedupe_next_source_candidates(all_next_source_candidates)
    all_support_source_candidates = dedupe_support_source_candidates(all_support_source_candidates)

    pages_with_candidates = [
        s for s in source_candidates
        if s.analysed and s.discoveredProgrammeCandidateCount > 0
    ]

    if pages_with_candidates:
        pages_with_candidates.sort(
            key=lambda s: (s.discoveredProgrammeCandidateCount, s.score),
            reverse=True,
        )
        best = pages_with_candidates[0]
        summary.bestSourceUrl = best.url
        summary.bestSourceScore = best.score
        summary.bestSourceProgrammeCandidateCount = best.discoveredProgrammeCandidateCount

    source_candidates.sort(
        key=lambda s: (s.discoveredProgrammeCandidateCount, s.score),
        reverse=True,
    )

    return (
        summary,
        source_candidates[: request.max_source_links],
        all_discovered_programme_candidates,
        all_next_source_candidates,
        all_support_source_candidates,
    )


def classify_crawl_discovery_mode(
    root_page_type: str,
    filtered_links: list[dict],
    api_diags: list[CrawlApiDiagnostic],
    forms: list[CrawlSearchFormDiagnostic],
    inputs: list[CrawlInputDiagnostic],
    buttons: list[CrawlButtonDiagnostic],
    embedded_json: list[CrawlEmbeddedJsonDiagnostic],
    text_blocks: list[CrawlProgrammeTextBlockDiagnostic],
    programme_candidates: Optional[list[CrawlProgrammeCandidate]] = None,
) -> str:
    """
    Classify what kind of seed page this appears to be.

    This is diagnostic only and should not block the response.
    """
    del filtered_links

    programme_candidates = programme_candidates or []
    true_programme_candidates = [
        c for c in programme_candidates
        if getattr(c, "candidateKind", "") in {"programme_detail", "programme_record_api"}
    ]
    candidate_count = len(true_programme_candidates)
    api_candidate_count = sum(1 for c in true_programme_candidates if c.source == "api")
    anchor_candidate_count = sum(1 for c in true_programme_candidates if c.source == "anchor")
    text_candidate_count = sum(1 for c in true_programme_candidates if c.source == "text_block")

    strong_api_count = sum(
        1 for a in api_diags
        if a.hasStrongSignal or a.programCount > 0 or a.score >= 45
    )

    has_search_ui = bool(forms or inputs or buttons)
    has_embedded_state = bool(embedded_json)
    has_text_blocks = bool(text_blocks)

    if candidate_count >= 3 and anchor_candidate_count >= max(3, api_candidate_count):
        return "programme_listing_with_anchor_candidates"

    if candidate_count >= 3 and api_candidate_count > anchor_candidate_count:
        return "api_driven_programme_candidates"

    if candidate_count >= 3 and text_candidate_count > 0:
        return "programme_card_candidates"

    if strong_api_count > 0 and candidate_count == 0:
        return "api_driven_listing_candidates_not_extracted"

    if has_search_ui and candidate_count == 0:
        return "search_shell_or_filter_page_no_candidates"

    if has_embedded_state and candidate_count == 0:
        return "embedded_state_possible_listing"

    if has_text_blocks and candidate_count == 0:
        return "programme_cards_without_candidate_urls"

    if root_page_type == "listing" and candidate_count == 0:
        return "listing_without_programme_candidates"

    if root_page_type == "detail":
        return "detail_page_seed"

    return "unknown"


async def detect_seed_page_type_from_rendered_page(
    page,
    seed_url: str,
    warnings: list[str],
) -> str:
    """
    Best-effort page type detection for the seed page.

    This is diagnostic only.
    It must not affect link filtering.
    It must not call OpenRouter.
    """
    try:
        html = await page.content()

        try:
            text = await page.locator("body").inner_text(timeout=5000)
        except Exception:
            text = ""

        render_stats = RenderStats(
            htmlLength=len(html),
            textLength=len(text),
            linkCount=0,
            programLinkCount=0,
            programCardCount=0,
            capturedApiCount=0,
            capturedProgramCount=0,
            paginationPagesFound=0,
            renderTimeMs=0,
        )

        render_response = RenderResponse(
            url=seed_url,
            html=html,
            text=text,
            links=[],
            programLinks=[],
            programCards=[],
            capturedApis=[],
            stats=render_stats,
            warnings=[],
            source="playwright",
        )

        markdown = build_extraction_markdown(render_response, seed_url)
        return detect_page_type(markdown, seed_url)

    except Exception as e:
        warnings.append(f"Seed page type detection skipped: {str(e)[:120]}")
        return "unknown"


async def build_crawl_seed_extraction_markdown(
    *,
    page,
    seed_url: str,
    page_type: str,
    filtered_links: list[dict],
    api_diagnostics: list[CrawlApiDiagnostic],
) -> tuple[str, dict]:
    """Build the normal seed/listing extraction input from the crawl render."""
    html_text = await page.content()
    try:
        body_text = await page.locator("body").inner_text(timeout=5000)
    except Exception:
        body_text = ""

    program_links = [
        RenderLink(
            text=str(link.get("text") or ""),
            href=str(link.get("href") or ""),
            title=str(link.get("title") or ""),
        )
        for link in (filtered_links or [])[:300]
        if link.get("text") or link.get("href")
    ]
    captured_apis = [
        CapturedApiResponse(
            endpointUrl=api.url,
            contentType=api.contentType,
            score=api.score,
            bodyPreview=api.bodyPreview,
            programCount=api.programCount,
            hasStrongSignal=api.hasStrongSignal,
        )
        for api in (api_diagnostics or [])[:20]
    ]
    render_response = RenderResponse(
        url=seed_url,
        html=html_text,
        text=body_text,
        links=[],
        programLinks=program_links,
        programCards=[],
        capturedApis=captured_apis,
        stats=RenderStats(
            htmlLength=len(html_text),
            textLength=len(body_text),
            linkCount=len(program_links),
            programLinkCount=len(program_links),
            programCardCount=0,
            capturedApiCount=len(captured_apis),
            capturedProgramCount=sum(
                int(api.programCount or 0) for api in captured_apis
            ),
            paginationPagesFound=0,
            renderTimeMs=0,
        ),
        warnings=[],
        source="playwright crawl seed",
    )

    markdown = build_extraction_markdown(render_response, seed_url)
    preparser_ran = False
    if page_type == "detail":
        markdown = strip_detail_page_listing_context(markdown)
    elif page_type == "listing":
        markdown = preparse_program_blocks(markdown)
        preparser_ran = True

    if page_type == "detail":
        markdown, compaction = compact_detail_markdown_for_extraction(
            markdown,
            max_chars=MAX_EXTRACTION_MARKDOWN_CHARS,
            preserve_description=True,
        )
    else:
        markdown, compaction = compact_markdown_for_extraction(
            markdown,
            max_chars=MAX_EXTRACTION_MARKDOWN_CHARS,
        )

    return markdown, {
        "pageType": page_type,
        "preparserRan": preparser_ran,
        "markdownChars": len(markdown or ""),
        "compaction": compaction,
    }


async def run_normal_seed_extraction_from_crawl_page(
    *,
    page,
    seed_url: str,
    page_type: str,
    extraction_mode: str,
    filtered_links: list[dict],
    api_diagnostics: list[CrawlApiDiagnostic],
) -> tuple[
    list[ExtractedProgram],
    list[CatalogCourseRow],
    str,
    list[str],
    dict,
]:
    """Run the original seed/listing model extraction without detail visits."""
    markdown, extraction_debug = await build_crawl_seed_extraction_markdown(
        page=page,
        seed_url=seed_url,
        page_type=page_type,
        filtered_links=filtered_links,
        api_diagnostics=api_diagnostics,
    )
    if extraction_mode == "catalog":
        rows, model_used, catalog_debug = await run_catalog_model_extraction(
            markdown=markdown,
            source_url=seed_url,
            page_type=page_type,
        )
        extraction_debug["catalog"] = catalog_debug
        extraction_debug["rowsBeforeParsing"] = int(
            catalog_debug.get("rowsBeforeParsing", len(rows))
        )
        extraction_debug["rowsAfterParsing"] = int(
            catalog_debug.get("rowsAfterParsing", len(rows))
        )
        return [], rows, model_used, [], extraction_debug

    audit_timing: dict = {}
    programmes, model_used, model_warnings = (
        await run_programme_model_extraction(
            markdown=markdown,
            source_url=seed_url,
            page_type=page_type,
            timing_diagnostics=audit_timing,
        )
    )
    extraction_debug["audit"] = audit_timing
    extraction_debug["rowsBeforeParsing"] = int(
        audit_timing.get("rowsBeforeParsing", len(programmes))
    )
    extraction_debug["rowsAfterParsing"] = int(
        audit_timing.get("rowsAfterParsing", len(programmes))
    )
    return programmes, [], model_used, model_warnings, extraction_debug


def clean_card_text(text: str) -> str:
    if not text:
        return ""
    lines = []
    seen  = set()
    for raw_line in text.splitlines():
        line = " ".join(raw_line.split()).strip()
        if not line:
            continue
        key = line.lower()
        if key in seen:
            continue
        seen.add(key)
        lines.append(line)
    cleaned = "\n".join(lines).strip()
    if len(cleaned) > 2500:
        cleaned = cleaned[:2500] + "\n[...card text truncated...]"
    return cleaned


def is_strong_program_title(title: str) -> bool:
    if not title or len(title.strip()) < 3 or len(title.strip()) > 180:
        return False
    lower = title.lower()
    if has_any_keyword(lower, GENERIC_REJECT_KEYWORDS):
        return False
    return has_any_keyword(lower, STRONG_PROGRAM_TITLE_KEYWORDS) or has_any_keyword(lower, PROGRAM_KEYWORDS)


def should_keep_program_card(title: str, url: str, card_text: str) -> bool:
    title     = (title     or "").strip()
    url       = (url       or "").strip()
    card_text = (card_text or "").strip()
    if not card_text:
        return False
    if not title and not url:
        return False
    blob = f"{title} {url} {card_text}".lower()
    if has_any_keyword(blob, GENERIC_REJECT_KEYWORDS):
        if not is_strong_program_title(title) and not is_likely_program_link({"text": title, "href": url}):
            return False
    has_program_signal = has_any_keyword(blob, PROGRAM_KEYWORDS)
    has_detail_signal  = has_any_keyword(blob, PROGRAM_CARD_KEYWORDS)
    has_strong_title   = is_strong_program_title(title)
    has_program_url    = is_likely_program_link({"text": title, "href": url})
    if not has_program_signal and not has_program_url and not has_strong_title:
        return False
    if not has_detail_signal and len(card_text) < 120:
        return has_strong_title or has_program_url
    return True



# ---------------------------------------------------------------------------
# Snapshot and page-intent helpers
# ---------------------------------------------------------------------------

def slug_tokens_from_url(url: str) -> list[str]:
    from urllib.parse import urlparse
    path = (urlparse(url).path or "").lower()
    slug = path.strip("/").split("/")[-1] if path.strip("/") else ""
    stop = {"course", "courses", "programme", "programmes", "program", "programs", "study", "ba", "bsc", "ma", "msc", "hons", "degree"}
    return [t for t in re.split(r"[^a-z0-9]+", slug) if len(t) >= 3 and t not in stop]


DETAIL_SNAPSHOT_HIGH_VALUE_TERMS = (
    "fees",
    "tuition",
    "duration",
    "study mode",
    "mode of study",
    "entry requirements",
    "english language",
    "ielts",
    "modules",
    "course structure",
    "credits",
    "location",
    "language",
    "start date",
    "intake",
)
DETAIL_SNAPSHOT_POLLUTION_TERMS = (
    "open day",
    "open days",
    "event",
    "events",
    "request a prospectus",
    "chat to us",
    "related courses",
    "similar courses",
    "course search",
    "navigation",
    "menu",
    "footer",
    "cookie",
    "privacy",
)


def snapshot_choice_with_reason(snapshot: dict, reason: str = "") -> dict:
    chosen = dict(snapshot or {})
    if reason:
        chosen["choiceReason"] = reason
    return chosen


def snapshot_text_for_selection(snapshot: dict) -> str:
    if not snapshot:
        return ""
    return f"{snapshot.get('text', '')}\n{str(snapshot.get('html', ''))}".lower()


def count_snapshot_terms(snapshot: dict, terms: tuple[str, ...]) -> int:
    blob = snapshot_text_for_selection(snapshot)
    return sum(blob.count(term) for term in terms)


def count_snapshot_program_linkish_items(snapshot: dict) -> int:
    html_text = str((snapshot or {}).get("html", "") or "")
    visible_text = str((snapshot or {}).get("text", "") or "")
    href_count = len(re.findall(r"href=[\"'][^\"']*/courses?/[^\"']+", html_text, flags=re.IGNORECASE))
    card_count = len(re.findall(r"\b(programme|program|course)\s+card\b", visible_text, flags=re.IGNORECASE))
    related_count = len(re.findall(r"\b(related|similar)\s+(courses|programmes|programs)\b", visible_text, flags=re.IGNORECASE))
    return href_count + card_count + related_count


def detail_interacted_snapshot_passes_quality_checks(initial: dict, interacted: dict) -> tuple[bool, str]:
    high_value_gain = max(
        0,
        count_snapshot_terms(interacted, DETAIL_SNAPSHOT_HIGH_VALUE_TERMS)
        - count_snapshot_terms(initial, DETAIL_SNAPSHOT_HIGH_VALUE_TERMS),
    )
    pollution_gain = max(
        0,
        count_snapshot_terms(interacted, DETAIL_SNAPSHOT_POLLUTION_TERMS)
        - count_snapshot_terms(initial, DETAIL_SNAPSHOT_POLLUTION_TERMS),
    )
    program_linkish_gain = max(
        0,
        count_snapshot_program_linkish_items(interacted)
        - count_snapshot_program_linkish_items(initial),
    )

    if high_value_gain <= 0:
        return False, "interacted snapshot did not add high-value programme detail terms"
    if pollution_gain > max(4, high_value_gain * 2):
        return False, "interacted snapshot added too much open-day/navigation/listing pollution"
    if program_linkish_gain >= 12 and high_value_gain < 3:
        return False, "interacted snapshot added many more programme links/cards without enough detail gain"

    return True, "interacted snapshot exceeded detail-page switch margin and added high-value programme sections"


def score_page_snapshot(requested_url: str, snapshot_url: str, html: str, text: str) -> int:
    """Score how well a captured snapshot matches the requested university page."""
    lower_text = (text or "").lower()
    lower_html = (html or "").lower()
    combined = (lower_text + "\n" + lower_html[:20_000]).lower()
    kind = infer_url_page_kind(requested_url)
    score = 0

    if text and len(text.strip()) > 500:
        score += min(len(text.strip()) // 250, 40)
    if html and len(html) > 5000:
        score += 10

    # URL stability matters. A click that navigates away should usually lose.
    try:
        from urllib.parse import urlparse
        req = urlparse(requested_url)
        snap = urlparse(snapshot_url or requested_url)
        if req.netloc == snap.netloc:
            score += 10
        if req.path.rstrip("/") == snap.path.rstrip("/"):
            score += 30
        elif snap.path and req.path and req.path.rstrip("/") not in snap.path.rstrip("/"):
            score -= 35
    except Exception:
        pass

    tokens = slug_tokens_from_url(requested_url)
    token_hits = sum(1 for t in tokens if t in combined)
    score += token_hits * 14
    if tokens and token_hits == 0 and kind == "detail":
        score -= 30

    detail_terms = [
        "course overview", "programme overview", "entry requirements",
        "fees and funding", "tuition", "international fee", "duration",
        "intake", "start date", "study mode", "modules", "course structure",
        "what you will study", "admissions", "apply now", "campus",
    ]
    listing_terms = [
        "find a course", "search courses", "our courses", "all courses",
        "undergraduate courses", "postgraduate courses", "filter by",
        "view course", "course search",
    ]
    degree_terms = ["ba (hons)", "bsc", "msc", "ma ", "mba", "phd", "foundation degree", "bachelor", "master"]

    detail_hits = sum(1 for t in detail_terms if t in combined)
    listing_hits = sum(1 for t in listing_terms if t in combined)
    degree_hits = sum(1 for t in degree_terms if t in combined)

    if kind == "detail":
        score += detail_hits * 8
        score += degree_hits * 6
        if listing_hits >= 3 and detail_hits < 3:
            score -= 20
    elif kind == "listing":
        score += listing_hits * 10
        score += degree_hits * 5
        # Many course links on a listing page are valuable even if visible text is messy.
        linkish = len(re.findall(r"href=[\"'][^\"']*/courses?/[^\"']+", html or "", flags=re.IGNORECASE))
        score += min(linkish * 4, 60)

    bad_terms = [
        "student portfolio advice", "portfolio advice", "what is a portfolio",
        "why is a portfolio important", "cookie preferences", "privacy policy",
        "terms and conditions", "login", "sign in",
    ]
    bad_hits = sum(1 for t in bad_terms if t in combined)
    score -= bad_hits * 18

    return int(score)


async def capture_page_snapshot(page, label: str, requested_url: str) -> dict:
    html = ""
    text = ""
    try:
        html = await page.content()
    except Exception:
        html = ""
    try:
        text = await page.locator("body").inner_text(timeout=5000)
    except Exception:
        text = text_from_html(html)
    url = page.url
    return {
        "label": label,
        "url": url,
        "html": html or "",
        "text": text or "",
        "score": score_page_snapshot(requested_url, url, html or "", text or ""),
    }


def choose_best_snapshot(initial: dict, interacted: dict, requested_url: str) -> dict:
    """Choose the best page snapshot, preferring the interacted version only when it clearly improves content."""
    if not initial:
        return snapshot_choice_with_reason(interacted, "")
    if not interacted:
        return snapshot_choice_with_reason(initial, "")

    kind = infer_url_page_kind(requested_url)
    initial_score = int(initial.get("score", 0))
    interacted_score = int(interacted.get("score", 0))

    # For detail pages, be conservative: a strong initial snapshot should not be
    # replaced by a tiny post-interaction score gain that may be dynamic noise.
    if kind == "detail":
        if initial_score >= DETAIL_SNAPSHOT_INITIAL_STRONG_SCORE:
            if interacted_score < initial_score + DETAIL_SNAPSHOT_SWITCH_MARGIN:
                return snapshot_choice_with_reason(
                    initial,
                    "Using preserved initial detail-page snapshot because initial score was strong and interacted improvement was below detail-page switch margin.",
                )

            quality_ok, quality_reason = detail_interacted_snapshot_passes_quality_checks(initial, interacted)
            if quality_ok:
                return snapshot_choice_with_reason(
                    interacted,
                    f"Using interacted detail-page snapshot because {quality_reason}.",
                )

            return snapshot_choice_with_reason(
                initial,
                f"Using preserved initial detail-page snapshot because {quality_reason}.",
            )

        if interacted_score >= initial_score + 8:
            return snapshot_choice_with_reason(
                interacted,
                "Using interacted detail-page snapshot because initial detail-page snapshot was weak and interacted content scored higher.",
            )

        return snapshot_choice_with_reason(
            initial,
            "Using preserved initial detail-page snapshot because interacted content did not clearly improve a weak initial snapshot.",
        )

    # For listings, scrolling/load-more can be useful, so accept smaller gains.
    if interacted_score >= initial_score:
        return snapshot_choice_with_reason(interacted, "")
    return snapshot_choice_with_reason(initial, "")


def count_program_links_in_markdown(markdown: str) -> int:
    if not markdown:
        return 0
    return len(re.findall(r"^- \[[^\]]+\]\(https?://[^)]+\)", markdown, flags=re.MULTILINE))

# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------

@app.get("/")
async def health():
    return {"status": "ok", "service": "uniscrape-render-api"}


@app.get("/databases/status")
async def database_status():
    return {"status": "prototype", "connected": False}


@app.post("/render", response_model=RenderResponse)
async def render(
    request: RenderRequest,
    authenticated_user: dict = Depends(require_approved_user),
):
    """
    Render a university page with Playwright.

    v3.0 additions:
    - Network request capture (capturedApis)
    - Pagination auto-navigation
    All v2.2 fields preserved: html, text, links, programLinks, programCards, stats, warnings.
    """
    url_str  = str(request.url)
    warnings = []
    start_ms = time.time() * 1000

    if _browser is None:
        raise HTTPException(status_code=503, detail="Browser not ready. Try again in a moment.")

    context = None

    # Accumulated captured network responses across all pages (including pagination)
    captured_responses_raw: list[dict] = []

    # Accumulated HTML from all pages visited (main page + pagination pages)
    all_html_parts: list[str] = []
    all_text_parts: list[str] = []

    try:
        context = await _browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1280, "height": 900},
            java_script_enabled=True,
        )
        page = await context.new_page()

        # ----------------------------------------------------------------
        # Network response capture listener
        # ----------------------------------------------------------------
        async def on_response(response):
            """Capture XHR/fetch responses that look like course data APIs."""
            if len(captured_responses_raw) >= MAX_CAPTURED_RESPONSES:
                return
            try:
                resp_url      = response.url
                content_type  = response.headers.get("content-type", "")

                if not should_capture_response(resp_url, content_type):
                    return

                # Only capture successful responses
                if response.status < 200 or response.status >= 300:
                    return

                body = await response.text()
                if not body or len(body) < 50:
                    return

                body = body[:MAX_RESPONSE_BODY_CHARS]

                captured_responses_raw.append({
                    "url":          resp_url,
                    "contentType":  content_type,
                    "body":         body,
                })
            except Exception:
                pass  # Never crash render because of a capture failure

        page.on("response", on_response)

        # Block images/fonts but NOT scripts or XHR
        await page.route(
            "**/*.{png,jpg,jpeg,gif,webp,svg,woff,woff2,ttf,otf,mp4,mp3,pdf}",
            lambda route: route.abort()
        )

        # ----------------------------------------------------------------
        # Step 1: Navigate
        # ----------------------------------------------------------------
        await page.goto(url_str, timeout=NAVIGATION_TIMEOUT_MS, wait_until="domcontentloaded")

        # ----------------------------------------------------------------
        # Step 2: Wait for network idle
        # ----------------------------------------------------------------
        try:
            await page.wait_for_load_state("networkidle", timeout=NETWORK_IDLE_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            warnings.append("networkidle timed out; continued with available content.")

        # ----------------------------------------------------------------
        # Step 3: Dismiss cookie banners
        # ----------------------------------------------------------------
        await dismiss_cookie_banners(page)

        # ----------------------------------------------------------------
        # Step 4: Preserve an initial snapshot BEFORE risky interactions
        # ----------------------------------------------------------------
        initial_snapshot = await capture_page_snapshot(page, "initial", url_str)
        url_page_kind = infer_url_page_kind(url_str)

        # ----------------------------------------------------------------
        # Step 5: Interact carefully. Detail pages are treated conservatively
        # so helper clicks cannot replace the real course page content.
        # ----------------------------------------------------------------
        if url_page_kind == "detail":
            await auto_scroll(page, max_scrolls=4, delay_ms=POST_SCROLL_WAIT_MS)
            await expand_details_and_tabs(page, max_clicks=40, warnings=warnings, preserve_url=True)
            await auto_scroll(page, max_scrolls=2, delay_ms=POST_SCROLL_WAIT_MS)
            pages_followed = 0
        else:
            await auto_scroll(page, max_scrolls=10, delay_ms=POST_SCROLL_WAIT_MS)
            await click_load_more_buttons(page, max_clicks=5, warnings=warnings)
            await expand_details_and_tabs(page, max_clicks=60, warnings=warnings, preserve_url=True)
            await auto_scroll(page, max_scrolls=5, delay_ms=POST_SCROLL_WAIT_MS)
            pages_followed = 0

        # ----------------------------------------------------------------
        # Step 6: Final wait and interacted snapshot
        # ----------------------------------------------------------------
        await asyncio.sleep(POST_LOAD_WAIT_MS / 1000)
        interacted_snapshot = await capture_page_snapshot(page, "interacted", url_str)
        chosen_snapshot = choose_best_snapshot(initial_snapshot, interacted_snapshot, url_str)

        snapshot_choice_reason = str(chosen_snapshot.get("choiceReason", "") or "")
        if snapshot_choice_reason:
            warnings.append(snapshot_choice_reason)
        elif chosen_snapshot.get("label") == "initial" and interacted_snapshot.get("score", 0) < initial_snapshot.get("score", 0):
            warnings.append(
                f"Using initial page snapshot because post-interaction content scored lower "
                f"({interacted_snapshot.get('score', 0)} vs {initial_snapshot.get('score', 0)})."
            )
        elif chosen_snapshot.get("label") == "initial" and url_page_kind == "detail":
            warnings.append("Using preserved initial detail-page snapshot to avoid interaction-corrupted content.")

        # ----------------------------------------------------------------
        # Step 7: Optional pagination only for listing-like URLs/pages
        # ----------------------------------------------------------------
        if url_page_kind != "detail":
            try:
                pages_followed = await follow_pagination(page, url_str, warnings)
            except Exception as e:
                warnings.append(f"Pagination check failed: {str(e)[:80]}")

            if pages_followed > 0:
                try:
                    paginated_snapshot = await capture_page_snapshot(page, "paginated", url_str)
                    # Append paginated listing text/html as extra context but do not replace
                    # the best main snapshot unless it scores better.
                    if paginated_snapshot.get("score", 0) > chosen_snapshot.get("score", 0):
                        chosen_snapshot = paginated_snapshot
                    all_html_parts.append(paginated_snapshot.get("html", ""))
                    all_text_parts.append(paginated_snapshot.get("text", ""))
                except Exception:
                    pass

        # ----------------------------------------------------------------
        # Step 8: Use the chosen snapshot as the primary rendered page content
        # ----------------------------------------------------------------
        main_html = chosen_snapshot.get("html", "")
        main_text = chosen_snapshot.get("text", "")
        all_html_parts.insert(0, main_html)
        all_text_parts.insert(0, main_text)

        # ----------------------------------------------------------------
        # Step 11: Process captured network responses
        # ----------------------------------------------------------------
        captured_apis: list[CapturedApiResponse] = []

        for cap in captured_responses_raw:
            body         = cap["body"]
            resp_url     = cap["url"]
            content_type = cap["contentType"]

            score, has_strong_signal = score_captured_body(resp_url, body, content_type)

            # Try to parse as JSON and extract program records. JSON program records
            # are the only captured responses that should reliably outrank page text.
            programs: list[CapturedProgram] = []
            try:
                parsed = json.loads(body)
                programs = extract_programs_from_json(parsed, source_url=url_str)
            except Exception:
                pass

            if programs:
                score = max(score, min(len(programs) * 20, 160))
                has_strong_signal = True

            # Keep only genuinely useful captures. This excludes vendor JS and
            # weak HTML/script previews that polluted the old markdown.
            if score < 25 and not programs:
                continue

            preview_limit = 5000 if programs else 1500
            captured_apis.append(CapturedApiResponse(
                endpointUrl=resp_url,
                contentType=content_type,
                score=score,
                bodyPreview=body[:preview_limit],
                programs=programs[:200],
                programCount=len(programs),
                hasStrongSignal=has_strong_signal,
            ))

        # Sort by score descending so frontend sees best candidates first
        captured_apis.sort(key=lambda x: x.score, reverse=True)
        captured_apis = captured_apis[:MAX_CAPTURED_RESPONSES]

        if not captured_apis:
            warnings.append("No useful API/XHR responses captured; page may use client-side rendering with no public data endpoint.")

        # ----------------------------------------------------------------
        # Step 12: Extract all links (from main page HTML)
        # ----------------------------------------------------------------
        raw_links = []
        try:
            # Navigate back to main page for link extraction if we paginated
            if pages_followed > 0:
                await page.goto(url_str, timeout=NAVIGATION_TIMEOUT_MS, wait_until="domcontentloaded")
                await asyncio.sleep(1)

            raw_links = await page.eval_on_selector_all(
                "a",
                """els => els.map(a => ({
                    text:  (a.innerText || a.textContent || '').trim().slice(0, 200),
                    href:  a.href || '',
                    title: a.title || ''
                })).filter(x => x.text || x.href)"""
            )
        except Exception:
            warnings.append("Could not extract page links.")

        seen_hrefs = set()
        links: list[RenderLink] = []
        for lnk in raw_links:
            href = lnk.get("href", "")
            if href and href in seen_hrefs:
                continue
            if href:
                seen_hrefs.add(href)
            links.append(RenderLink(**lnk))
            if len(links) >= MAX_LINKS:
                break

        program_links = [
            lnk for lnk in links
            if is_likely_program_link({"text": lnk.text, "href": lnk.href})
        ][:MAX_PROGRAM_LINKS]

        # ----------------------------------------------------------------
        # Step 13: Extract program cards (from main page)
        # ----------------------------------------------------------------
        raw_cards = []
        try:
            raw_cards = await page.evaluate(
                """
                () => {
                    const programKeywords = [
                        'course','courses','programme','programmes','program','programs',
                        'undergraduate','postgraduate','bachelor','master','masters',
                        'msc','ma','mba','bsc','ba','beng','phd','doctorate',
                        'diploma','certificate','degree','study'
                    ];
                    const detailKeywords = [
                        'duration','intake','start date','study mode','mode','delivery',
                        'delivered','campus','location','fees','fee','tuition','entry',
                        'requirements','qualification','award','level','ucas',
                        'full-time','part-time','online','blended','on campus','on-campus'
                    ];
                    const badKeywords = [
                        'cookie','privacy','newsletter','follow us','social',
                        'login','sign in','menu','navigation','portfolio advice',
                        'what is a portfolio','why is a portfolio important'
                    ];
                    const selectors = [
                        'article','li','[class*="course"]','[class*="program"]',
                        '[class*="programme"]','[class*="card"]','[class*="result"]',
                        '[class*="listing"]','[data-testid*="course"]',
                        '[data-testid*="program"]','[data-testid*="programme"]'
                    ];
                    function norm(s) { return (s||'').replace(/\\s+/g,' ').trim(); }
                    function lineText(el) { return (el.innerText||el.textContent||'').trim(); }
                    function hasAny(text,kws) { const t=text.toLowerCase(); return kws.some(k=>t.includes(k)); }
                    function scoreElement(el) {
                        const text=lineText(el), lower=text.toLowerCase();
                        if(!text||text.length<30||text.length>2200) return -999;
                        if(hasAny(lower,badKeywords)&&!hasAny(lower,programKeywords)) return -200;
                        const links=Array.from(el.querySelectorAll('a[href]'));
                        const headings=Array.from(el.querySelectorAll('h1,h2,h3,h4,h5,h6'));
                        const detailHits=detailKeywords.filter(k=>lower.includes(k)).length;
                        const programHits=programKeywords.filter(k=>lower.includes(k)).length;
                        let score=0;
                        score+=Math.min(text.length/60,25);
                        score+=links.length*10;
                        score+=headings.length*10;
                        score+=programHits*15;
                        score+=detailHits*20;
                        const classBlob=((el.id||'')+' '+(el.className||'')).toLowerCase();
                        if(/course|program|programme|card|result|listing/.test(classBlob)) score+=30;
                        if(/footer|header|nav|menu|cookie|modal|banner|portfolio/.test(classBlob)) score-=45;
                        if(!links.length&&!headings.length) score-=30;
                        return score;
                    }
                    const nodeSet=new Set();
                    selectors.forEach(sel=>{ document.querySelectorAll(sel).forEach(el=>nodeSet.add(el)); });
                    const candidates=Array.from(nodeSet).map(el=>{
                        const text=lineText(el);
                        const links=Array.from(el.querySelectorAll('a[href]')).map(a=>({
                            text:norm(a.innerText||a.textContent||''),href:a.href||'',title:a.title||''
                        })).filter(x=>x.text||x.href);
                        const headings=Array.from(el.querySelectorAll('h1,h2,h3,h4,h5,h6'))
                            .map(h=>norm(h.innerText||h.textContent||'')).filter(Boolean);
                        let title=headings[0]||'';
                        if(!title&&links.length) title=links[0].text||links[0].title||'';
                        const url=links.length?links[0].href:'';
                        return {title:norm(title).slice(0,250),url,text,
                            score:scoreElement(el),
                            source:((el.tagName||'').toLowerCase()+(el.className?'.'+String(el.className).replace(/\\s+/g,'.'):'')).slice(0,200)};
                    }).filter(c=>c.score>45).sort((a,b)=>b.score-a.score);
                    const unique=[], seen=new Set();
                    for(const c of candidates){
                        const titleKey=(c.title||'').toLowerCase();
                        const textKey=(c.text||'').toLowerCase().slice(0,250);
                        const urlKey=(c.url||'').toLowerCase();
                        const key=urlKey||titleKey||textKey;
                        if(!key||seen.has(key)) continue;
                        if(!c.title&&!c.url) continue;
                        const isDuplicateParent=unique.some(u=>{
                            const small=(u.text||'').toLowerCase();
                            const big=(c.text||'').toLowerCase();
                            return small.length>80&&big.length>small.length*1.8&&big.includes(small);
                        });
                        if(isDuplicateParent) continue;
                        seen.add(key);
                        unique.push(c);
                        if(unique.length>=300) break;
                    }
                    return unique.map(c=>({title:c.title,url:c.url,text:c.text,source:c.source}));
                }
                """
            )
        except Exception:
            warnings.append("Could not extract grouped program cards.")

        program_cards: list[ProgramCard] = []
        seen_card_keys: set[str] = set()
        for card in raw_cards:
            title     = (card.get("title") or "").strip()
            url_      = (card.get("url")   or "").strip()
            card_text = clean_card_text(card.get("text") or "")
            source    = (card.get("source") or "").strip()
            if not should_keep_program_card(title, url_, card_text):
                continue
            key = (url_ or title or card_text[:120]).lower()
            if key in seen_card_keys:
                continue
            seen_card_keys.add(key)
            program_cards.append(ProgramCard(title=title, url=url_, text=card_text, source=source))
            if len(program_cards) >= MAX_PROGRAM_CARDS:
                break

        # ----------------------------------------------------------------
        # Step 14: Warnings
        # ----------------------------------------------------------------
        html = main_html  # primary HTML is the chosen page snapshot
        text = "\n\n---\n\n".join(p for p in all_text_parts if p and p.strip())

        if not text.strip():
            warnings.append("No visible body text extracted.")
        if len(links) < 5:
            warnings.append("Very few links found after rendering.")
        if not program_links:
            warnings.append("No likely program links found.")
        if not program_cards:
            warnings.append("No grouped program cards found.")
        if len(html) < 2000:
            warnings.append("Rendered HTML is short; page may not have fully loaded.")

        total_captured_programs = sum(a.programCount for a in captured_apis)

        # ----------------------------------------------------------------
        # Step 15: Stats
        # ----------------------------------------------------------------
        render_time_ms = int(time.time() * 1000 - start_ms)
        stats = RenderStats(
            htmlLength=len(html),
            textLength=len(text),
            linkCount=len(links),
            programLinkCount=len(program_links),
            programCardCount=len(program_cards),
            capturedApiCount=len(captured_apis),
            capturedProgramCount=total_captured_programs,
            paginationPagesFound=pages_followed,
            renderTimeMs=render_time_ms,
            snapshotChosen=str(chosen_snapshot.get("label", "")),
            initialSnapshotScore=int(initial_snapshot.get("score", 0)),
            interactedSnapshotScore=int(interacted_snapshot.get("score", 0)),
            finalPageUrl=str(chosen_snapshot.get("url", url_str)),
        )

        return RenderResponse(
            url=url_str,
            html=html,
            text=text,
            links=links,
            programLinks=program_links,
            programCards=program_cards,
            capturedApis=captured_apis,
            stats=stats,
            warnings=warnings,
            source="playwright",
        )

    except PlaywrightTimeoutError:
        raise HTTPException(
            status_code=504,
            detail=f"Page load timed out after {NAVIGATION_TIMEOUT_MS // 1000}s: {url_str}",
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Render failed: {str(e)}")
    finally:
        if context:
            await context.close()


@app.post("/verify-access", response_model=VerifyAccessResponse)
async def verify_access(request: VerifyAccessRequest):
    """Legacy shared-access-code check retained only for old clients."""
    require_valid_access_code(
        verify_access_code_from_request(request),
        not_configured_detail="SHARED_PASSWORD not configured.",
        invalid_detail="Invalid access code.",
    )

    return VerifyAccessResponse(ok=True, valid=True)


@app.get("/auth/config-check")
async def auth_config_check():
    """
    Diagnostic endpoint - confirms the server has the auth env vars it needs
    without exposing the actual secret values. Use this to debug sign-in
    issues before suspecting the Google token itself.
    """
    return {
        "google_client_id_configured": bool(GOOGLE_CLIENT_ID),
        "google_client_id_suffix": (
            GOOGLE_CLIENT_ID[-20:] if GOOGLE_CLIENT_ID else ""
        ),
        "session_secret_configured": bool(SESSION_SECRET),
        "admin_email_count": len(ADMIN_EMAILS),
        "admin_emails": sorted(ADMIN_EMAILS),
    }


@app.post("/auth/google", response_model=AuthStatusResponse)
async def auth_google(request: GoogleSignInRequest):
    """
    Verify a Google ID token and return the user's current access state.
    """
    payload = verify_google_id_token(request.id_token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid Google token.")

    email = (payload.get("email") or "").lower().strip()
    if not email:
        raise HTTPException(
            status_code=401,
            detail="Google token had no verified email.",
        )

    is_admin = email in ADMIN_EMAILS

    if is_admin:
        existing = _approved_users.get(email)
        name = existing["name"] if existing else ""
        if not name:
            return AuthStatusResponse(
                status="needs_name",
                email=email,
                is_admin=True,
            )
        token = create_session_token(email, name, True)
        return AuthStatusResponse(
            status="approved",
            email=email,
            name=name,
            is_admin=True,
            session_token=token,
        )

    if email in _approved_users:
        name = _approved_users[email]["name"]
        token = create_session_token(email, name, False)
        return AuthStatusResponse(
            status="approved",
            email=email,
            name=name,
            is_admin=False,
            session_token=token,
        )

    if email not in _pending_users:
        _pending_users[email] = {
            "email": email,
            "requested_at": datetime.now(timezone.utc).isoformat(),
        }
    return AuthStatusResponse(
        status="pending",
        email=email,
        is_admin=False,
    )


@app.post("/auth/set-name", response_model=AuthStatusResponse)
async def auth_set_name(
    request: SetNameRequest,
    authorization: str = Header(default=""),
):
    """
    Compatibility route; the frontend must use /auth/set-name-with-token.
    """
    raise HTTPException(
        status_code=400,
        detail="Use /auth/set-name-with-token instead.",
    )


@app.post("/auth/set-name-with-token", response_model=AuthStatusResponse)
async def auth_set_name_with_token(
    request: GoogleSignInRequest,
    name: str = "",
):
    """
    Verify the Google token again and store the chosen display name.
    """
    payload = verify_google_id_token(request.id_token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid Google token.")

    email = (payload.get("email") or "").lower().strip()
    clean_name = (name or "").strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Name is required.")
    if len(clean_name) > 80:
        clean_name = clean_name[:80]

    is_admin = email in ADMIN_EMAILS

    if not is_admin and email not in _approved_users:
        raise HTTPException(status_code=403, detail="Not approved yet.")

    _approved_users[email] = {
        "name": clean_name,
        "email": email,
        "approved_at": _approved_users.get(email, {}).get(
            "approved_at",
            datetime.now(timezone.utc).isoformat(),
        ),
        "is_admin": is_admin,
    }
    _pending_users.pop(email, None)

    token = create_session_token(email, clean_name, is_admin)
    return AuthStatusResponse(
        status="approved",
        email=email,
        name=clean_name,
        is_admin=is_admin,
        session_token=token,
    )


@app.get("/auth/status", response_model=AuthStatusResponse)
async def auth_status(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
):
    """Check whether a stored session token is still valid."""
    user = await require_approved_user(credentials)
    token = credentials.credentials if credentials else ""
    return AuthStatusResponse(
        status="approved",
        email=user["email"],
        name=user["name"],
        is_admin=user["is_admin"],
        session_token=token,
    )


@app.get("/admin/pending", response_model=List[PendingUserOut])
async def admin_list_pending(_user: dict = Depends(require_admin_user)):
    return [PendingUserOut(**value) for value in _pending_users.values()]


@app.get("/admin/approved", response_model=List[ApprovedUserOut])
async def admin_list_approved(_user: dict = Depends(require_admin_user)):
    return [ApprovedUserOut(**value) for value in _approved_users.values()]


@app.post("/admin/approve")
async def admin_approve(
    request: ApprovalActionRequest,
    _user: dict = Depends(require_admin_user),
):
    email = request.email.lower().strip()
    if email not in _pending_users:
        raise HTTPException(
            status_code=404,
            detail="No pending request for this email.",
        )
    _pending_users.pop(email)
    _approved_users[email] = {
        "name": "",
        "email": email,
        "approved_at": datetime.now(timezone.utc).isoformat(),
        "is_admin": False,
    }
    return {"status": "approved", "email": email}


@app.post("/admin/reject")
async def admin_reject(
    request: ApprovalActionRequest,
    _user: dict = Depends(require_admin_user),
):
    email = request.email.lower().strip()
    _pending_users.pop(email, None)
    return {"status": "rejected", "email": email}


@app.post("/ucas/jobs", response_model=UcasJobStatusResponse)
async def create_ucas_job_route(
    request: UcasJobCreateRequest,
    authenticated_user: dict = Depends(require_approved_user),
):
    """
    Create a slow, resumable UCAS extraction job.

    This is an explicit UCAS-only connector route: static HTTP, no browser, no
    model calls. The existing synchronous UCAS connector remains available for
    small compatibility runs.
    """
    url_str = str(request.url)
    if not is_ucas_url(url_str):
        raise HTTPException(
            status_code=400,
            detail="URL is not a supported UCAS course search/detail URL.",
        )
    try:
        job = create_ucas_job(url_str)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if request.autostart:
        schedule_ucas_job(job.job_id)
    return UcasJobStatusResponse(**job.status_payload())


@app.get("/ucas/jobs/{job_id}", response_model=UcasJobStatusResponse)
async def get_ucas_job_route(
    job_id: str,
    authenticated_user: dict = Depends(require_approved_user),
):
    """Return UCAS job progress for frontend polling."""
    job = get_ucas_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="UCAS job not found.")
    return UcasJobStatusResponse(**job.status_payload())


@app.get(
    "/ucas/jobs/{job_id}/results",
    response_model=UcasJobResultsResponse,
)
async def get_ucas_job_results_route(
    job_id: str,
    authenticated_user: dict = Depends(require_approved_user),
):
    """Return catalog-compatible rows collected so far by a UCAS job."""
    job = get_ucas_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="UCAS job not found.")
    return UcasJobResultsResponse(**job.results_payload())


@app.post("/ucas/jobs/{job_id}/cancel", response_model=UcasJobStatusResponse)
async def cancel_ucas_job_route(
    job_id: str,
    authenticated_user: dict = Depends(require_approved_user),
):
    """Cancel a running or queued UCAS background job."""
    job = cancel_ucas_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="UCAS job not found.")
    return UcasJobStatusResponse(**job.status_payload())


@app.post("/extract", response_model=ExtractResponse)
async def extract(
    request: ExtractRequest,
    authenticated_user: dict = Depends(require_approved_user),
):
    """
    Full acquisition + extraction pipeline.

    Secured with an approved Google/session bearer token.
    Uses the existing /render logic to acquire page data, then builds extraction
    markdown and calls OpenRouter. Debug controls diagnostics only.
    """
    response_started_at = datetime.now(timezone.utc)
    response_started_monotonic = time.monotonic()
    url_str = str(request.url)
    requested_extraction_mode = getattr(request, "extractionMode", "audit")

    # UCAS is an explicit deterministic source connector. Route it before
    # model configuration, Playwright rendering, generic discovery, or depth-1.
    if is_ucas_url(url_str):
        ucas_result = await extract_ucas(url_str)
        return build_ucas_extract_response(
            ucas_result,
            seed_url=url_str,
            requested_mode=requested_extraction_mode,
            debug_requested=bool(request.debug),
            extract_details_requested=bool(request.extract_details),
            started_at=response_started_at,
            started_monotonic=response_started_monotonic,
        )

    extraction_mode = normalize_extraction_mode(requested_extraction_mode)
    debug_extraction_mode = {
        "requested": requested_extraction_mode,
        "normalized": extraction_mode,
        "usedCatalogMode": extraction_mode == "catalog",
    }
    normal_rows_before_parsing = 0
    normal_rows_after_parsing = 0

    if not OPENROUTER_API_KEY:
        raise HTTPException(status_code=503, detail="Server not configured: OPENROUTER_API_KEY not set.")

    # Reuse /render as the single source of truth for acquisition.
    render_data = await render(
        RenderRequest(url=request.url),
        authenticated_user=authenticated_user,
    )
    canonical_seed_url = (
        render_data.stats.finalPageUrl
        if render_data.stats and render_data.stats.finalPageUrl
        else url_str
    )
    rendered_html = render_data.html or ""
    cleaned_html = (
        text_from_html(
            rendered_html,
            limit=max(MAX_EXTRACTION_MARKDOWN_CHARS * 3, 160_000),
        )
        if request.debug else ""
    )

    markdown = build_extraction_markdown(render_data, url_str)
    raw_markdown = markdown

    markdown_before_preparser = markdown
    page_type = detect_page_type(markdown_before_preparser, url_str)

    if page_type == "detail":
        markdown = strip_detail_page_listing_context(markdown_before_preparser)
        preparser_ran = False
    elif page_type == "listing":
        markdown = preparse_program_blocks(markdown_before_preparser)
        preparser_ran = True
    else:
        markdown = markdown_before_preparser
        preparser_ran = False

    markdown_chars_before = len(markdown_before_preparser or "")
    markdown_chars_after = len(markdown or "")
    preparsed_markdown = markdown
    if extraction_mode == "audit" and page_type == "detail" and rendered_html:
        structured_detail_text = detail_text_from_html(
            rendered_html,
            limit=max(MAX_EXTRACTION_MARKDOWN_CHARS * 3, 160_000),
        )
        description_detection = detect_programme_description_section(
            structured_detail_text
        )
        preserved_description = build_preserved_description_markdown(
            description_detection.get("body", "")
        )
        if preserved_description:
            markdown = f"{preserved_description}\n\n{markdown}".strip()
    if extraction_mode == "audit" and page_type == "detail":
        markdown, markdown_compaction_diagnostics = (
            compact_detail_markdown_for_extraction(
                markdown,
                max_chars=MAX_EXTRACTION_MARKDOWN_CHARS,
                preserve_description=True,
            )
        )
    else:
        markdown, markdown_compaction_diagnostics = compact_markdown_for_extraction(
            markdown,
            max_chars=MAX_EXTRACTION_MARKDOWN_CHARS,
        )
    markdown_chars_after_compaction = len(markdown or "")
    model_prompt_hash = ""
    if request.debug:
        if extraction_mode == "catalog":
            model_prompt_hash = build_catalog_model_prompt_hash(
                markdown=markdown,
                source_url=url_str,
                page_type=page_type,
            )
        else:
            model_prompt_hash = build_programme_model_prompt_hash(
                markdown=markdown,
                source_url=url_str,
                page_type=page_type,
            )

    debug_pipeline_fingerprints = {
        "renderedHtmlHash": stable_text_hash(rendered_html),
        "cleanedHtmlHash": stable_text_hash(cleaned_html),
        "rawMarkdownHash": stable_text_hash(raw_markdown),
        "preparsedMarkdownHash": stable_text_hash(preparsed_markdown),
        "compactedMarkdownHash": stable_text_hash(markdown),
        "modelPromptHash": model_prompt_hash,
        "renderedHtmlChars": len(rendered_html),
        "cleanedHtmlChars": len(cleaned_html),
        "rawMarkdownChars": len(raw_markdown or ""),
        "preparsedMarkdownChars": markdown_chars_after,
        "compactedMarkdownChars": markdown_chars_after_compaction,
        "pageType": page_type,
        "extractionMode": extraction_mode,
    } if request.debug else {}

    warnings = list(render_data.warnings or [])
    warnings.append(
        f"Detected page type: {page_type}; preparser ran: {'yes' if preparser_ran else 'no'}."
    )
    if request.debug and extraction_mode_was_unknown(requested_extraction_mode):
        warnings.append(
            f"Unknown extractionMode={requested_extraction_mode!r}; defaulted to audit."
        )
    warnings.append(f"Extraction mode: {extraction_mode}.")
    if markdown_compaction_diagnostics.get("wasCompacted"):
        warnings.append(
            "Smart markdown compaction selected high-value extraction sections within the existing markdown budget."
        )

    if page_type == "detail":
        warnings.append(
            "Detail-page safety active: listing links/cards were removed from model markdown and model output will be limited to the best matching programme."
        )

    terminal_candidates: list[CrawlProgrammeCandidate] = []
    if not request.extract_details:
        try:
            terminal_candidates = build_extract_response_candidates(
                render_data,
                url_str,
            )
        except Exception as exc:
            warnings.append(
                "Terminal candidate discovery from rendered extraction data "
                f"failed: {str(exc)[:200]}"
            )

    if render_data_is_security_challenge(render_data, markdown):
        warning = "Rendered page appears to be a Cloudflare/security verification page, not university content."
        warnings.append(warning)

        if request.debug:
            (
                _security_programmes,
                _security_catalog_rows,
                security_response_fields,
                _security_terminal_info,
            ) = finalize_extraction_response(
                route_name="/extract",
                handler_name="extract",
                request_url=url_str,
                canonical_seed_url=canonical_seed_url,
                extraction_mode=extraction_mode,
                extract_details_requested=bool(
                    request.extract_details
                ),
                debug_requested=True,
                partial=False,
                extracted_programmes=[],
                extracted_catalog_rows=[],
                candidates=[],
                warnings=warnings,
                started_at=response_started_at,
                started_monotonic=response_started_monotonic,
                normal_extraction_attempted=False,
                candidate_discovery_attempted=False,
                apply_terminal_fallback=False,
                final_output_source="security_challenge",
            )
            return ExtractResponse(
                markdown=markdown,
                renderStats=render_data.stats,
                warnings=warnings,
                modelUsed=OPENROUTER_MODEL,
                source="debug - blocked/security challenge detected",
                debug=True,
                pageType=page_type,
                preparserRan=preparser_ran,
                markdownCharsBeforePreparser=markdown_chars_before,
                markdownCharsAfterPreparser=markdown_chars_after,
                markdownCharsAfterCompaction=markdown_chars_after_compaction,
                debugMarkdownCompaction=markdown_compaction_diagnostics,
                debugPipelineFingerprints=debug_pipeline_fingerprints,
                debugExtractionMode=debug_extraction_mode,
                debugCatalogExtraction={
                    "rowCount": 0,
                    "parserWarnings": [],
                    "dedupedRows": 0,
                    "promptType": "catalog" if extraction_mode == "catalog" else "",
                    "skippedModelCall": True,
                } if extraction_mode == "catalog" else {},
                **security_response_fields,
            )

        raise HTTPException(
            status_code=422,
            detail=warning + " Run /extract with debug=true to inspect the markdown.",
        )

    if request.extract_details:
        base_programmes: list[ExtractedProgram] = []
        base_catalog_rows: list[CatalogCourseRow] = []
        base_catalog_debug: dict = {}
        base_audit_debug: dict = {}
        model_used = OPENROUTER_MODEL

        if OPENROUTER_API_KEY:
            try:
                if extraction_mode == "catalog":
                    (
                        base_catalog_rows,
                        model_used,
                        base_catalog_debug,
                    ) = await run_catalog_model_extraction(
                        markdown=markdown,
                        source_url=url_str,
                        page_type=page_type,
                    )
                    normal_rows_before_parsing = int(
                        base_catalog_debug.get(
                            "rowsBeforeParsing",
                            len(base_catalog_rows),
                        )
                    )
                    normal_rows_after_parsing = len(base_catalog_rows)
                else:
                    (
                        base_programmes,
                        model_used,
                        base_model_warnings,
                    ) = await run_programme_model_extraction(
                        markdown=markdown,
                        source_url=url_str,
                        page_type=page_type,
                        timing_diagnostics=base_audit_debug,
                    )
                    warnings.extend(base_model_warnings or [])
                    normal_rows_before_parsing = int(
                        base_audit_debug.get(
                            "rowsBeforeParsing",
                            len(base_programmes),
                        )
                    )
                    normal_rows_after_parsing = len(base_programmes)
            except Exception as exc:
                warnings.append(
                    "Seed/listing extraction failed; continuing with independent "
                    f"detail tasks: {str(exc)[:300]}"
                )
        else:
            warnings.append(
                "OPENROUTER_API_KEY is not configured; detail tasks will be recorded "
                "as failed model calls rather than aborting the whole request."
            )

        depth_response: Optional[CrawlResponse] = None
        depth_one_failed = False
        try:
            depth_response = await crawl(CrawlRequest(
                url=request.url,
                debug=request.debug,
                extractionMode=extraction_mode,
                discover_sources=True,
                extract_details=True,
                max_detail_pages=request.max_detail_pages,
                include_detail_markdown_debug=request.include_detail_markdown_debug,
                enrich_detail_fields=request.enrich_detail_fields,
                include_non_award_short_courses=bool(
                    request.include_non_award_short_courses
                ),
                max_field_enrichment_links_per_programme=request.max_field_enrichment_links_per_programme,
                max_total_field_enrichment_pages=request.max_total_field_enrichment_pages,
                max_field_enrichment_chars_per_page=request.max_field_enrichment_chars_per_page,
                expand_detail_accordions=request.expand_detail_accordions,
                expand_enrichment_accordions=request.expand_enrichment_accordions,
                use_scoped_enrichment_cache=request.use_scoped_enrichment_cache,
            ), authenticated_user=authenticated_user)
        except HTTPException as exc:
            depth_one_failed = True
            warnings.append(
                "Depth-1 discovery/detail processing failed; returning any seed "
                f"results that succeeded: {str(exc.detail)[:300]}"
            )
        except Exception as exc:
            depth_one_failed = True
            warnings.append(
                "Depth-1 discovery/detail processing failed; returning any seed "
                f"results that succeeded: {str(exc)[:300]}"
            )

        if depth_response:
            warnings.extend(depth_response.warnings or [])
            model_used = depth_response.modelUsed or model_used

        base_programmes, rejected_base_programmes = filter_generic_depth_one_records(
            base_programmes,
            allow_non_award_short_courses=bool(
                request.include_non_award_short_courses
            ),
        )
        base_catalog_rows, rejected_base_catalog_rows = filter_generic_depth_one_records(
            base_catalog_rows,
            allow_non_award_short_courses=bool(
                request.include_non_award_short_courses
            ),
        )
        rejected_generic_base_rows = (
            rejected_base_programmes + rejected_base_catalog_rows
        )
        if rejected_generic_base_rows:
            warnings.append(
                f"Rejected {rejected_generic_base_rows} generic category row(s) "
                "from the seed/listing extraction before depth-1 merge."
            )

        detail_programmes = (
            list(depth_response.programmes or [])
            if depth_response and extraction_mode == "audit"
            else []
        )
        detail_catalog_rows = (
            list(depth_response.catalogRows or [])
            if depth_response and extraction_mode == "catalog"
            else []
        )
        merged_programmes = merge_audit_programme_collections(
            base_programmes,
            detail_programmes,
        )
        merged_programmes = synchronize_audit_row_compatibility(
            merged_programmes
        )
        merged_catalog_rows = merge_catalog_row_collections(
            base_catalog_rows,
            detail_catalog_rows,
        )
        for row in merged_catalog_rows:
            row.fees = clean_catalog_fee_values(row.fees)

        depth_summary = build_depth_one_summary_payload(
            summary=(
                depth_response.debugDetailExtraction
                if depth_response
                else None
            ),
            diagnostics=(
                depth_response.diagnostics if depth_response else None
            ),
        )
        if not depth_summary:
            applied_cap = (
                request.max_detail_pages
                if request.max_detail_pages
                and request.max_detail_pages > 0
                else None
            )
            depth_summary = {
                "detailRunMode": (
                    "capped" if applied_cap is not None else "uncapped"
                ),
                "detailCapRequested": request.max_detail_pages,
                "detailCapApplied": applied_cap,
                "requestMaxRuntimeMs": None,
                "requestMaxDetailRuntimeMs": None,
                "modelCallCapRequested": None,
                "modelCallCapApplied": None,
                "detailStopReason": "",
                "detailStopSource": "",
                "eligibleDetailCandidateCount": 0,
                "baseRowsCreated": len(
                    base_catalog_rows
                    if extraction_mode == "catalog"
                    else base_programmes
                ),
                "baseFallbackRowsUsed": 0,
                "detailsPlanned": 0,
                "detailsAttempted": 0,
                "detailsSucceeded": 0,
                "detailsFailed": 0,
                "detailsSkipped": 0,
                "detailSkippedReasons": {},
                "detailCompletionStatus": "failed",
                "finalRowsReturned": len(
                    merged_catalog_rows
                    if extraction_mode == "catalog"
                    else merged_programmes
                ),
                "rowsDroppedAfterCandidateDiscovery": 0,
                "rowDropReasons": {},
                "rowPreservationStatus": "complete",
                "enrichmentEnabled": bool(
                    ENABLE_DETAIL_ENRICHMENT
                    and request.enrich_detail_fields
                ),
                "enrichmentSkipped": bool(
                    request.extract_details
                    and not (
                        ENABLE_DETAIL_ENRICHMENT
                        and request.enrich_detail_fields
                    )
                ),
                "enrichmentSkippedReason": (
                    "temporarily_disabled_for_depth_one_stabilization"
                    if request.extract_details and not ENABLE_DETAIL_ENRICHMENT
                    else "request_disabled"
                    if (
                        request.extract_details
                        and not request.enrich_detail_fields
                    )
                    else ""
                ),
                "enrichmentPagesPlanned": 0,
                "enrichmentPagesRendered": 0,
                "enrichmentPagesParsed": 0,
            }
        final_depth_rows = (
            merged_catalog_rows
            if extraction_mode == "catalog"
            else merged_programmes
        )
        depth_summary["baseRowsCreated"] = max(
            int(depth_summary.get("baseRowsCreated", 0) or 0),
            len(base_catalog_rows if extraction_mode == "catalog" else base_programmes),
        )
        depth_summary["finalRowsReturned"] = len(final_depth_rows)
        depth_summary["rowsDroppedAfterCandidateDiscovery"] = max(
            0,
            int(depth_summary.get("baseRowsCreated", 0) or 0)
            - len(final_depth_rows),
        )
        depth_summary["rowDropReasons"] = (
            {
                "missing final fallback row": (
                    depth_summary["rowsDroppedAfterCandidateDiscovery"]
                )
            }
            if depth_summary["rowsDroppedAfterCandidateDiscovery"]
            else {}
        )
        depth_summary["rowPreservationStatus"] = (
            "complete"
            if depth_summary["rowsDroppedAfterCandidateDiscovery"] == 0
            else "incomplete"
        )
        depth_debug = {}
        if request.debug:
            depth_debug = {
                "summary": depth_summary,
                "tasks": [
                    task.model_dump()
                    for task in (
                        depth_response.debugDetailExtractions
                        if depth_response
                        else []
                    )
                ],
            }
            debug_extraction_mode["depthOne"] = depth_debug

        if request.max_detail_pages and request.max_detail_pages > 0:
            warnings.append(
                "Depth-1 detail extraction was explicitly enabled with a "
                f"{request.max_detail_pages}-page cap."
            )
        else:
            warnings.append(
                "Depth-1 detail extraction was explicitly enabled in uncapped mode."
            )

        audit_final_output_source = "depth_one_detail_merge"
        depth_candidate_count = (
            depth_response.discoveredProgrammeCount
            if depth_response
            else 0
        )
        depth_partial = bool(
            depth_one_failed
            or (depth_response and depth_response.partial)
        )
        (
            merged_programmes,
            merged_catalog_rows,
            depth_response_fields,
            depth_terminal_info,
        ) = finalize_extraction_response(
            route_name="/extract",
            handler_name="extract",
            request_url=url_str,
            canonical_seed_url=canonical_seed_url,
            extraction_mode=extraction_mode,
            extract_details_requested=True,
            debug_requested=bool(request.debug),
            partial=depth_partial,
            extracted_programmes=merged_programmes,
            extracted_catalog_rows=merged_catalog_rows,
            candidates=(
                depth_response.programmeCandidates
                if depth_response
                else []
            ),
            warnings=warnings,
            started_at=response_started_at,
            started_monotonic=response_started_monotonic,
            normal_extraction_attempted=True,
            normal_rows_before_parsing=normal_rows_before_parsing,
            normal_rows_after_parsing=normal_rows_after_parsing,
            candidate_discovery_attempted=bool(depth_response),
            candidate_count=depth_candidate_count,
            final_candidate_count=(
                depth_response.diagnostics.finalCandidateCount
                if depth_response and depth_response.diagnostics
                else depth_candidate_count
            ),
            apply_terminal_fallback=False,
            base_rows_created=int(
                depth_summary.get("baseRowsCreated", 0) or 0
            ),
            detail_pages_planned=int(
                depth_summary.get("detailsPlanned", 0)
                or depth_summary.get("detailPagesPlanned", 0)
                or 0
            ),
            detail_pages_attempted=int(
                depth_summary.get("detailsAttempted", 0)
                or depth_summary.get("detailPagesAttempted", 0)
                or 0
            ),
            detail_pages_succeeded=int(
                depth_summary.get("detailsSucceeded", 0)
                or depth_summary.get("detailPagesSucceeded", 0)
                or 0
            ),
            detail_rows_created=int(
                depth_summary.get("detailsSucceeded", 0)
                or depth_summary.get("detailPagesSucceeded", 0)
                or 0
            ),
            base_fallback_rows_used=int(
                depth_summary.get("baseFallbackRowsUsed", 0) or 0
            ),
            final_output_source=audit_final_output_source,
        )
        return ExtractResponse(
            markdown=markdown,
            renderStats=render_data.stats,
            warnings=warnings,
            modelUsed=model_used or OPENROUTER_MODEL,
            source="playwright + depth-1 detail extraction",
            debug=request.debug,
            pageType=page_type,
            preparserRan=preparser_ran,
            markdownCharsBeforePreparser=markdown_chars_before,
            markdownCharsAfterPreparser=markdown_chars_after,
            markdownCharsAfterCompaction=markdown_chars_after_compaction,
            debugMarkdownCompaction=(
                markdown_compaction_diagnostics if request.debug else {}
            ),
            debugPipelineFingerprints=(
                debug_pipeline_fingerprints if request.debug else {}
            ),
            debugExtractionMode=debug_extraction_mode if request.debug else {},
            debugCatalogExtraction=(
                {
                    **base_catalog_debug,
                    "depthOne": depth_debug,
                    "mergedRowCount": len(merged_catalog_rows),
                }
                if request.debug and extraction_mode == "catalog"
                else {}
            ),
            depthOneSummary=depth_summary,
            normalExtractionAttempted=True,
            normalExtractionReturnedRows=normal_rows_after_parsing,
            candidateFallbackRowsCreated=depth_terminal_info[
                "candidateFallbackRowsCreated"
            ],
            candidateDiscoveryOnly=False,
            **depth_response_fields,
        )

    model_used = OPENROUTER_MODEL

    if extraction_mode == "catalog":
        catalog_rows: list[CatalogCourseRow] = []
        catalog_debug: dict = {}
        catalog_error: Optional[Exception] = None
        try:
            catalog_rows, model_used, catalog_debug = await run_catalog_model_extraction(
                markdown=markdown,
                source_url=url_str,
                page_type=page_type,
            )
            normal_rows_before_parsing = int(
                catalog_debug.get("rowsBeforeParsing", len(catalog_rows))
            )
            normal_rows_after_parsing = len(catalog_rows)
        except ValueError as exc:
            catalog_error = exc
        except httpx.HTTPStatusError as exc:
            catalog_error = exc
        except Exception as exc:
            catalog_error = exc

        normal_row_count = len(catalog_rows)
        if catalog_error and terminal_candidates:
            warnings.append(
                "Normal catalog extraction failed, so terminal candidate "
                f"fallback was evaluated: {str(catalog_error)[:300]}"
            )
        elif catalog_error:
            if isinstance(catalog_error, ValueError):
                raise HTTPException(status_code=422, detail=str(catalog_error))
            if isinstance(catalog_error, httpx.HTTPStatusError):
                raise HTTPException(
                    status_code=502,
                    detail=f"OpenRouter request failed: {str(catalog_error)}",
                )
            raise HTTPException(
                status_code=502,
                detail=(
                    "Catalog model extraction failed: "
                    f"{str(catalog_error)}"
                ),
            )

        (
            _terminal_programmes,
            catalog_rows,
            catalog_response_fields,
            terminal_fallback_info,
        ) = finalize_extraction_response(
            route_name="/extract",
            handler_name="extract",
            request_url=url_str,
            canonical_seed_url=canonical_seed_url,
            extraction_mode="catalog",
            extract_details_requested=False,
            debug_requested=bool(request.debug),
            partial=False,
            extracted_programmes=[],
            extracted_catalog_rows=catalog_rows,
            candidates=terminal_candidates,
            warnings=warnings,
            started_at=response_started_at,
            started_monotonic=response_started_monotonic,
            normal_extraction_attempted=True,
            normal_rows_before_parsing=normal_rows_before_parsing,
            normal_rows_after_parsing=normal_row_count,
            candidate_discovery_attempted=True,
            candidate_count=len(terminal_candidates),
            candidate_fallback_rows_created=0,
            allow_non_award_short_courses=bool(
                request.include_non_award_short_courses
            ),
            base_rows_created=normal_row_count,
        )

        if not catalog_rows:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Model returned no valid catalog rows. "
                    f"Page type: {page_type}. Markdown length: {len(markdown)}. "
                    "Run /extract with debug=true to inspect content."
                ),
            )

        return ExtractResponse(
            markdown=markdown,
            renderStats=render_data.stats,
            warnings=warnings,
            modelUsed=model_used or OPENROUTER_MODEL,
            source=(
                "playwright + terminal candidate fallback"
                if terminal_fallback_info["candidateFallbackRowsCreated"] > 0
                else "playwright + openrouter catalog"
            ),
            debug=request.debug,
            pageType=page_type,
            preparserRan=preparser_ran,
            markdownCharsBeforePreparser=markdown_chars_before,
            markdownCharsAfterPreparser=markdown_chars_after,
            markdownCharsAfterCompaction=markdown_chars_after_compaction,
            debugMarkdownCompaction=(
                markdown_compaction_diagnostics if request.debug else {}
            ),
            debugPipelineFingerprints=(
                debug_pipeline_fingerprints if request.debug else {}
            ),
            debugExtractionMode=(
                debug_extraction_mode if request.debug else {}
            ),
            debugCatalogExtraction=(
                catalog_debug if request.debug else {}
            ),
            normalExtractionAttempted=True,
            normalExtractionReturnedRows=terminal_fallback_info[
                "normalExtractionReturnedRows"
            ],
            candidateFallbackRowsCreated=terminal_fallback_info[
                "candidateFallbackRowsCreated"
            ],
            candidateDiscoveryOnly=False,
            **catalog_response_fields,
        )

    validated: list[ExtractedProgram] = []
    audit_error: Optional[Exception] = None
    audit_extraction_debug: dict = {}
    try:
        validated, model_used, model_warnings = await run_programme_model_extraction(
            markdown=markdown,
            source_url=url_str,
            page_type=page_type,
            timing_diagnostics=audit_extraction_debug,
        )
        warnings.extend(model_warnings or [])
        normal_rows_before_parsing = int(
            audit_extraction_debug.get(
                "rowsBeforeParsing",
                len(validated),
            )
        )
        normal_rows_after_parsing = len(validated)
    except ValueError as exc:
        audit_error = exc
    except httpx.HTTPStatusError as exc:
        audit_error = exc
    except Exception as exc:
        audit_error = exc

    normal_row_count = len(validated)
    if audit_error and terminal_candidates:
        warnings.append(
            "Normal audit extraction failed, so terminal candidate fallback "
            f"was evaluated: {str(audit_error)[:300]}"
        )
    elif audit_error:
        if isinstance(audit_error, ValueError):
            raise HTTPException(status_code=422, detail=str(audit_error))
        if isinstance(audit_error, httpx.HTTPStatusError):
            raise HTTPException(
                status_code=502,
                detail=f"OpenRouter request failed: {str(audit_error)}",
            )
        raise HTTPException(
            status_code=502,
            detail=f"Model extraction failed: {str(audit_error)}",
        )

    (
        validated,
        _terminal_catalog_rows,
        audit_response_fields,
        terminal_fallback_info,
    ) = finalize_extraction_response(
        route_name="/extract",
        handler_name="extract",
        request_url=url_str,
        canonical_seed_url=canonical_seed_url,
        extraction_mode="audit",
        extract_details_requested=False,
        debug_requested=bool(request.debug),
        partial=False,
        extracted_programmes=validated,
        extracted_catalog_rows=[],
        candidates=terminal_candidates,
        warnings=warnings,
        started_at=response_started_at,
        started_monotonic=response_started_monotonic,
        normal_extraction_attempted=True,
        normal_rows_before_parsing=normal_rows_before_parsing,
        normal_rows_after_parsing=normal_row_count,
        candidate_discovery_attempted=True,
        candidate_count=len(terminal_candidates),
        candidate_fallback_rows_created=0,
        allow_non_award_short_courses=bool(
            request.include_non_award_short_courses
        ),
        base_rows_created=normal_row_count,
    )

    if not validated:
        raise HTTPException(
            status_code=422,
            detail=(
                "Model returned no valid programs. "
                f"Page type: {page_type}. Preparser ran: {'yes' if preparser_ran else 'no'}. "
                f"Markdown length: {len(markdown)}. Run /extract with debug=true to inspect content."
            ),
        )

    return ExtractResponse(
        markdown=markdown,
        renderStats=render_data.stats,
        warnings=warnings,
        modelUsed=model_used or OPENROUTER_MODEL,
        source=(
            "playwright + terminal candidate fallback"
            if terminal_fallback_info["candidateFallbackRowsCreated"] > 0
            else "playwright + openrouter"
        ),
        debug=request.debug,
        pageType=page_type,
        preparserRan=preparser_ran,
        markdownCharsBeforePreparser=markdown_chars_before,
        markdownCharsAfterPreparser=markdown_chars_after,
        markdownCharsAfterCompaction=markdown_chars_after_compaction,
        debugMarkdownCompaction=markdown_compaction_diagnostics if request.debug else {},
        debugPipelineFingerprints=debug_pipeline_fingerprints if request.debug else {},
        debugExtractionMode=debug_extraction_mode if request.debug else {},
        debugCatalogExtraction={},
        normalExtractionAttempted=True,
        normalExtractionReturnedRows=terminal_fallback_info[
            "normalExtractionReturnedRows"
        ],
        candidateFallbackRowsCreated=terminal_fallback_info[
            "candidateFallbackRowsCreated"
        ],
        candidateDiscoveryOnly=False,
        **audit_response_fields,
    )


@app.post(
    "/crawl",
    response_model=CrawlResponse,
    response_model_exclude_unset=True,
)
async def crawl(
    request: CrawlRequest,
    authenticated_user: dict = Depends(require_approved_user),
):
    """
    Depth-1 crawl and detail extraction endpoint.

    Detail pages and model extraction run when extract_details=true.
    Debug only controls the size of diagnostic output.
    """
    response_started_at = datetime.now(timezone.utc)
    response_started_monotonic = time.monotonic()
    url_str = str(request.url)
    canonical_seed_url = url_str
    requested_extraction_mode = getattr(
        request,
        "extractionMode",
        "audit",
    )

    # Keep UCAS out of generic discovery/depth-1 even when callers use the
    # lower-level public crawl endpoint directly.
    if is_ucas_url(url_str):
        ucas_result = await extract_ucas(url_str)
        return build_ucas_crawl_response(
            ucas_result,
            seed_url=url_str,
            requested_mode=requested_extraction_mode,
            debug_requested=bool(request.debug),
            extract_details_requested=bool(request.extract_details),
            started_at=response_started_at,
            started_monotonic=response_started_monotonic,
        )

    extraction_mode = normalize_extraction_mode(
        requested_extraction_mode
    )

    runtime = CrawlRuntimeBudget(
        max_runtime_ms=request.max_runtime_ms,
        soft_timeout_buffer_ms=request.soft_timeout_buffer_ms,
        max_discovery_runtime_ms=request.max_discovery_runtime_ms,
        max_detail_runtime_ms=request.max_detail_runtime_ms,
        total_runtime_limit_explicit=request_field_was_explicitly_set(
            request,
            "max_runtime_ms",
        ),
        detail_runtime_limit_explicit=request_field_was_explicitly_set(
            request,
            "max_detail_runtime_ms",
        ),
    )
    warnings: list[str] = []
    diagnostics = CrawlDiagnostics()
    universal_job = create_universal_job(url_str, source_type="generic")
    universal_job.start()
    universal_job.set_phase("classification", "universal crawl request started")
    diagnostics.extractDetailsRequested = bool(request.extract_details)
    diagnostics.jobId = universal_job.job_id
    diagnostics.sourceType = universal_job.source_type
    diagnostics.status = universal_job.status
    diagnostics.phase = universal_job.phase
    diagnostics.candidateDiscoveryOnly = False
    diagnostics.searchApiReplayEnabled = bool(getattr(request, "replay_search_apis", True))
    diagnostics.requestMaxRuntimeMs = (
        int(request.max_runtime_ms)
        if request_field_was_explicitly_set(request, "max_runtime_ms")
        else None
    )
    diagnostics.requestMaxDetailRuntimeMs = (
        int(request.max_detail_runtime_ms)
        if request_field_was_explicitly_set(
            request,
            "max_detail_runtime_ms",
        )
        else None
    )
    diagnostics.modelCallCapRequested = request.max_model_calls_per_request
    diagnostics.modelCallCapApplied = None
    diagnostics.enrichmentEnabled = bool(
        ENABLE_DETAIL_ENRICHMENT and request.enrich_detail_fields
    )
    diagnostics.enrichmentSkipped = bool(
        request.extract_details and not diagnostics.enrichmentEnabled
    )
    diagnostics.enrichmentSkippedReason = (
        "temporarily_disabled_for_depth_one_stabilization"
        if request.extract_details and not ENABLE_DETAIL_ENRICHMENT
        else "request_disabled"
        if request.extract_details and not request.enrich_detail_fields
        else ""
    )

    if _browser is None:
        raise HTTPException(
            status_code=503,
            detail="Browser not ready.",
        )

    start_ms = time.time() * 1000
    captured_seed_responses: list[dict] = []
    debug_api_listing_candidates: list[CrawlApiListingCandidateDiagnostic] = []
    api_listing_metrics: dict = {}
    debug_search_api_replay: list[CrawlSearchApiReplayDiagnostic] = []
    search_api_replay_metrics: dict = {}
    diagnostics.configuredPaginationPageLimit = MAX_PAGINATION_PAGES
    diagnostics.seedAcquisition = {
        "acquisition_strategy": "playwright",
        "request_started_at": response_started_at.isoformat(),
        "request_finished_at": None,
        "duration_ms": 0,
        "http_status": None,
        "initial_url": url_str,
        "final_url": None,
        "redirect_count": 0,
        "response_content_type": "",
        "response_byte_or_character_count": 0,
        "rendered_dom_character_count": 0,
        "page_title": "",
        "programme_like_content_detected": False,
        "captured_api_response_count": 0,
        "timeout_indicator": False,
        "block_indicator": False,
        "captcha_indicator": False,
        "empty_page_indicator": False,
        "retry_count": 0,
        "terminal_outcome": "started",
        "evidence_snippets": [],
    }
    diagnostics.paginationStates = []
    diagnostics.paginationSummary = {}

    context = None
    page = None

    try:
        context = await _browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1280, "height": 900},
            java_script_enabled=True,
        )

        page = await context.new_page()

        async def on_seed_response(response):
            if len(captured_seed_responses) >= MAX_CAPTURED_RESPONSES:
                return
            try:
                resp_url = response.url
                content_type = response.headers.get("content-type", "")

                if not should_capture_response(resp_url, content_type):
                    return

                if response.status < 200 or response.status >= 300:
                    return

                body = await response.text()

                if not body or len(body) < 50:
                    return

                parsed_json = safe_parse_json_text(body)

                captured_seed_responses.append({
                    "url": resp_url,
                    "status": response.status,
                    "contentType": content_type,
                    "body": body[:MAX_RESPONSE_BODY_CHARS],
                    "json": parsed_json,
                })
            except Exception:
                pass

        page.on("response", on_seed_response)

        # Block heavy static assets. Do not block JS or XHR/fetch.
        await page.route(
            "**/*.{png,jpg,jpeg,gif,webp,svg,woff,woff2,ttf,otf,mp4,mp3,pdf}",
            lambda route: route.abort(),
        )

        seed_navigation_started = time.monotonic()
        seed_response = None
        try:
            seed_response = await page.goto(
                url_str,
                timeout=NAVIGATION_TIMEOUT_MS,
                wait_until="domcontentloaded",
            )
        except Exception as exc:
            diagnostics.seedAcquisition.update({
                "request_finished_at": datetime.now(timezone.utc).isoformat(),
                "duration_ms": int((time.monotonic() - seed_navigation_started) * 1000),
                "terminal_outcome": classify_failure_reason(
                    stage="seed_acquisition",
                    error=exc,
                ),
                "error": str(exc)[:500],
                "timeout_indicator": bool(
                    re.search(r"\btimeout|timed out\b", str(exc), re.IGNORECASE)
                ),
            })
            raise
        canonical_seed_url = page.url or url_str
        seed_redirect_count = 0
        if seed_response is not None:
            try:
                request_cursor = seed_response.request
                while request_cursor and request_cursor.redirected_from:
                    seed_redirect_count += 1
                    request_cursor = request_cursor.redirected_from
            except Exception:
                seed_redirect_count = 0
            try:
                diagnostics.seedAcquisition["http_status"] = seed_response.status
            except Exception:
                diagnostics.seedAcquisition["http_status"] = None
            try:
                headers = seed_response.headers or {}
                diagnostics.seedAcquisition["response_content_type"] = (
                    headers.get("content-type", "") or ""
                )
                content_length = headers.get("content-length")
                if content_length:
                    diagnostics.seedAcquisition["response_byte_or_character_count"] = int(content_length)
            except Exception:
                pass
        diagnostics.seedAcquisition.update({
            "request_finished_at": datetime.now(timezone.utc).isoformat(),
            "duration_ms": int((time.monotonic() - seed_navigation_started) * 1000),
            "final_url": canonical_seed_url,
            "redirect_count": seed_redirect_count,
            "terminal_outcome": "partial_success",
        })

        try:
            await page.wait_for_load_state(
                "networkidle",
                timeout=NETWORK_IDLE_TIMEOUT_MS,
            )
        except PlaywrightTimeoutError:
            warnings.append("networkidle timed out on seed page; continuing with rendered DOM.")

        # Reuse existing interaction helpers if available.
        try:
            await dismiss_cookie_banners(page)
        except Exception as e:
            warnings.append(f"Cookie dismissal skipped/failed: {str(e)[:100]}")

        try:
            initial_programme_urls = await collect_current_programme_url_set(
                page,
                url_str,
            )
        except Exception:
            initial_programme_urls = set()
        diagnostics.paginationStates.append({
            "state_index": len(diagnostics.paginationStates),
            "url": page.url or canonical_seed_url or url_str,
            "action_type": "initial",
            "action_target": None,
            "action_succeeded": True,
            "programme_urls_before": 0,
            "programme_urls_after": len(initial_programme_urls),
            "new_unique_urls": len(initial_programme_urls),
            "duration_ms": 0,
            "failure_reason": None,
        })
        programme_urls_seen_for_pagination = set(initial_programme_urls)

        scroll_before_urls = set(programme_urls_seen_for_pagination)
        scroll_started = time.monotonic()
        try:
            await auto_scroll(
                page,
                max_scrolls=10,
                delay_ms=POST_SCROLL_WAIT_MS,
            )
            scroll_after_urls = await collect_current_programme_url_set(
                page,
                url_str,
            )
            diagnostics.paginationStates.append({
                "state_index": len(diagnostics.paginationStates),
                "url": page.url or canonical_seed_url or url_str,
                "action_type": "scroll",
                "action_target": "auto_scroll listing page",
                "action_succeeded": True,
                "programme_urls_before": len(scroll_before_urls),
                "programme_urls_after": len(scroll_after_urls),
                "new_unique_urls": len(scroll_after_urls - programme_urls_seen_for_pagination),
                "duration_ms": int((time.monotonic() - scroll_started) * 1000),
                "failure_reason": None,
            })
            programme_urls_seen_for_pagination.update(scroll_after_urls)
        except Exception as e:
            warnings.append(f"Auto-scroll skipped/failed: {str(e)[:100]}")
            diagnostics.paginationStates.append({
                "state_index": len(diagnostics.paginationStates),
                "url": page.url or canonical_seed_url or url_str,
                "action_type": "scroll",
                "action_target": "auto_scroll listing page",
                "action_succeeded": False,
                "programme_urls_before": len(scroll_before_urls),
                "programme_urls_after": len(scroll_before_urls),
                "new_unique_urls": 0,
                "duration_ms": int((time.monotonic() - scroll_started) * 1000),
                "failure_reason": "unexpected_error",
            })

        load_more_before_urls = set(programme_urls_seen_for_pagination)
        load_more_started = time.monotonic()
        try:
            load_more_result = await click_load_more_buttons(
                page,
                max_clicks=5,
                warnings=warnings,
            )
            load_more_after_urls = await collect_current_programme_url_set(
                page,
                url_str,
            )
            load_more_failure = None
            if load_more_result.get("detected") and not load_more_result.get("succeeded"):
                load_more_failure = "pagination_action_failed"
            diagnostics.paginationStates.append({
                "state_index": len(diagnostics.paginationStates),
                "url": page.url or canonical_seed_url or url_str,
                "action_type": "load_more",
                "action_target": (
                    f"{load_more_result.get('attempted', 0)} load-more click(s)"
                    if load_more_result.get("detected")
                    else "no load-more control detected"
                ),
                "action_succeeded": bool(
                    not load_more_result.get("detected")
                    or load_more_result.get("succeeded")
                ),
                "programme_urls_before": len(load_more_before_urls),
                "programme_urls_after": len(load_more_after_urls),
                "new_unique_urls": len(load_more_after_urls - programme_urls_seen_for_pagination),
                "duration_ms": int((time.monotonic() - load_more_started) * 1000),
                "failure_reason": load_more_failure,
                "controls_detected": bool(load_more_result.get("detected")),
                "actions_attempted": int(load_more_result.get("attempted", 0)),
                "actions_succeeded": int(load_more_result.get("succeeded", 0)),
            })
            programme_urls_seen_for_pagination.update(load_more_after_urls)
        except NameError:
            warnings.append("click_load_more_buttons helper not found; skipped.")
            diagnostics.paginationStates.append({
                "state_index": len(diagnostics.paginationStates),
                "url": page.url or canonical_seed_url or url_str,
                "action_type": "load_more",
                "action_target": "helper unavailable",
                "action_succeeded": False,
                "programme_urls_before": len(load_more_before_urls),
                "programme_urls_after": len(load_more_before_urls),
                "new_unique_urls": 0,
                "duration_ms": int((time.monotonic() - load_more_started) * 1000),
                "failure_reason": "unexpected_error",
            })
        except Exception as e:
            warnings.append(f"Load-more clicking skipped/failed: {str(e)[:100]}")
            diagnostics.paginationStates.append({
                "state_index": len(diagnostics.paginationStates),
                "url": page.url or canonical_seed_url or url_str,
                "action_type": "load_more",
                "action_target": "load-more controls",
                "action_succeeded": False,
                "programme_urls_before": len(load_more_before_urls),
                "programme_urls_after": len(load_more_before_urls),
                "new_unique_urls": 0,
                "duration_ms": int((time.monotonic() - load_more_started) * 1000),
                "failure_reason": "pagination_action_failed",
            })

        try:
            try:
                await expand_details_and_tabs(
                    page,
                    max_clicks=20,
                    warnings=warnings,
                    preserve_url=True,
                )
            except TypeError:
                await expand_details_and_tabs(
                    page,
                    max_clicks=20,
                    warnings=warnings,
                )
        except NameError:
            warnings.append("expand_details_and_tabs helper not found; skipped.")
        except Exception as e:
            warnings.append(f"Accordion/tab expansion skipped/failed: {str(e)[:100]}")

        try:
            await asyncio.sleep(POST_LOAD_WAIT_MS / 1000)
        except Exception:
            pass

        root_page_type = await detect_seed_page_type_from_rendered_page(
            page=page,
            seed_url=url_str,
            warnings=warnings,
        )
        seed_h1 = ""
        seed_title = ""
        seed_text_sample = ""
        try:
            seed_h1 = " ".join(
                (await page.locator("h1").first.inner_text(timeout=1500)).split()
            ).strip()
        except Exception:
            seed_h1 = ""
        try:
            seed_title = " ".join((await page.title()).split()).strip()
        except Exception:
            seed_title = ""
        try:
            seed_text_sample = (
                await page.locator("body").inner_text(timeout=2500)
            )[:4000]
        except Exception:
            seed_text_sample = ""
        try:
            rendered_dom = await page.content()
        except Exception:
            rendered_dom = ""
        seed_content_blob = f"{seed_title}\n{seed_h1}\n{seed_text_sample}".lower()
        captcha_indicator = bool(
            re.search(r"\b(captcha|recaptcha|hcaptcha)\b", seed_content_blob)
        )
        block_indicator = bool(
            re.search(
                r"\b(access denied|blocked|cloudflare|security challenge|"
                r"too many requests|verify you are human)\b",
                seed_content_blob,
            )
        )
        empty_indicator = bool(
            len((rendered_dom or "").strip()) < 200
            and len((seed_text_sample or "").strip()) < 80
        )
        if not diagnostics.seedAcquisition.get("response_byte_or_character_count"):
            diagnostics.seedAcquisition["response_byte_or_character_count"] = len(
                rendered_dom or ""
            )
        diagnostics.seedAcquisition.update({
            "rendered_dom_character_count": len(rendered_dom or ""),
            "page_title": seed_title,
            "captcha_indicator": captcha_indicator,
            "block_indicator": block_indicator,
            "empty_page_indicator": empty_indicator,
            "terminal_outcome": (
                "captcha_detected"
                if captcha_indicator
                else "blocked_or_challenged"
                if block_indicator
                else "empty_rendered_dom"
                if empty_indicator
                else "success"
            ),
            "evidence_snippets": [
                snippet
                for snippet in [
                    seed_h1[:250],
                    seed_text_sample[:500],
                ]
                if snippet
            ],
        })
        seed_page_classification = classify_universal_page_type(
            url_str,
            title=seed_title,
            h1=seed_h1,
            nearby_text=seed_text_sample,
            current_page_role=root_page_type,
        ).as_dict()
        if (
            root_page_type == "detail"
            and seed_page_classification.get("pageType") != "programme_detail"
        ):
            seed_page_classification = {
                **seed_page_classification,
                "pageType": "programme_detail",
                "confidence": max(
                    80,
                    int(seed_page_classification.get("confidence") or 0),
                ),
                "reason": (
                    "rendered seed detector classified this page as detail"
                ),
                "signals": list(
                    dict.fromkeys(
                        list(seed_page_classification.get("signals") or [])
                        + ["rendered-page detector"]
                    )
                ),
            }
        diagnostics.seedPageType = str(
            seed_page_classification.get("pageType") or "unknown"
        )
        diagnostics.seedPageTypeReason = str(
            seed_page_classification.get("reason") or ""
        )
        diagnostics.seedPageClassifierConfidence = int(
            seed_page_classification.get("confidence") or 0
        )
        diagnostics.pageTypeClassifierSignals = list(
            seed_page_classification.get("signals") or []
        )
        diagnostics.directDetailMode = (
            diagnostics.seedPageType == "programme_detail"
            and not is_probable_homepage_url(url_str)
        )
        diagnostics.listingRequired = not diagnostics.directDetailMode
        universal_job.diagnostics["seedPageType"] = diagnostics.seedPageType
        universal_job.diagnostics["seedPageTypeReason"] = (
            diagnostics.seedPageTypeReason
        )
        universal_job.diagnostics["directDetailMode"] = (
            diagnostics.directDetailMode
        )
        universal_job.set_phase(
            "listing" if diagnostics.listingRequired else "detail",
            "seed page classification complete",
        )

        filtered_links, rejected_links, diagnostics = await collect_and_filter_programme_links(
            page=page,
            seed_url=url_str,
            max_pages=request.max_pages,
        )
        diagnostics.extractDetailsRequested = bool(request.extract_details)
        diagnostics.jobId = universal_job.job_id
        diagnostics.sourceType = universal_job.source_type
        diagnostics.status = universal_job.status
        diagnostics.phase = universal_job.phase
        diagnostics.seedPageType = str(
            seed_page_classification.get("pageType") or "unknown"
        )
        diagnostics.seedPageTypeReason = str(
            seed_page_classification.get("reason") or ""
        )
        diagnostics.seedPageClassifierConfidence = int(
            seed_page_classification.get("confidence") or 0
        )
        diagnostics.pageTypeClassifierSignals = list(
            seed_page_classification.get("signals") or []
        )
        diagnostics.directDetailMode = (
            diagnostics.seedPageType == "programme_detail"
            and not is_probable_homepage_url(url_str)
        )
        diagnostics.listingRequired = not diagnostics.directDetailMode
        diagnostics.requestMaxRuntimeMs = (
            int(request.max_runtime_ms)
            if request_field_was_explicitly_set(request, "max_runtime_ms")
            else None
        )
        diagnostics.requestMaxDetailRuntimeMs = (
            int(request.max_detail_runtime_ms)
            if request_field_was_explicitly_set(
                request,
                "max_detail_runtime_ms",
            )
            else None
        )
        diagnostics.modelCallCapRequested = request.max_model_calls_per_request
        diagnostics.modelCallCapApplied = None
        diagnostics.enrichmentEnabled = bool(
            ENABLE_DETAIL_ENRICHMENT and request.enrich_detail_fields
        )
        diagnostics.enrichmentSkipped = bool(
            request.extract_details and not diagnostics.enrichmentEnabled
        )
        diagnostics.enrichmentSkippedReason = (
            "temporarily_disabled_for_depth_one_stabilization"
            if request.extract_details and not ENABLE_DETAIL_ENRICHMENT
            else "request_disabled"
            if request.extract_details and not request.enrich_detail_fields
            else ""
        )

        search_forms, search_inputs, search_buttons = await collect_search_ui_diagnostics(page)
        embedded_json_hints = await collect_embedded_json_diagnostics(page)
        programme_text_blocks = await collect_programme_text_blocks(page)
        api_diagnostics = build_crawl_api_diagnostics(captured_seed_responses, url_str)
        programme_candidates, candidate_stats = build_unified_programme_candidates(
            filtered_links=filtered_links,
            captured_responses=captured_seed_responses,
            text_blocks=programme_text_blocks,
            seed_url=url_str,
        )
        diagnostics.candidateDiscoveryAttempted = True

        seed_api_listing_candidates: list[CrawlProgrammeCandidate] = []
        seed_embedded_state_candidates: list[CrawlProgrammeCandidate] = []
        seed_api_listing_start_ms = time.time() * 1000

        for cap in captured_seed_responses:
            body = cap.get("body") or ""
            resp_url = cap.get("url") or url_str
            content_type = cap.get("contentType") or ""
            json_obj = cap.get("json")
            if json_obj is None:
                json_obj = safe_parse_json_text(body)
            if json_obj is None:
                continue

            api_listing_metrics["sourcesScanned"] = int(api_listing_metrics.get("sourcesScanned", 0)) + 1
            try:
                _score_val, has_strong = score_captured_body(resp_url, body, content_type)
            except Exception:
                has_strong = False
            if has_strong:
                api_listing_metrics["strongSourcesScanned"] = int(api_listing_metrics.get("strongSourcesScanned", 0)) + 1

            extracted, scanned, rejected = extract_programme_candidates_from_api_json(
                json_obj=json_obj,
                source_url=resp_url,
                seed_url=url_str,
                debug_api_listing_candidates=debug_api_listing_candidates,
            )
            seed_api_listing_candidates.extend(extracted)
            api_listing_metrics["recordsScanned"] = int(api_listing_metrics.get("recordsScanned", 0)) + scanned
            api_listing_metrics["recordsRejected"] = int(api_listing_metrics.get("recordsRejected", 0)) + rejected

        try:
            seed_embedded_objects = await collect_embedded_state_objects_for_api_listing(page)
        except Exception:
            seed_embedded_objects = []

        for obj in seed_embedded_objects:
            extracted, scanned, rejected = extract_programme_candidates_from_api_json(
                json_obj=obj,
                source_url=url_str,
                seed_url=url_str,
                debug_api_listing_candidates=debug_api_listing_candidates,
            )
            seed_embedded_state_candidates.extend(extracted)
            api_listing_metrics["recordsScanned"] = int(api_listing_metrics.get("recordsScanned", 0)) + scanned
            api_listing_metrics["recordsRejected"] = int(api_listing_metrics.get("recordsRejected", 0)) + rejected

        if seed_api_listing_candidates or seed_embedded_state_candidates:
            programme_candidates.extend(seed_api_listing_candidates)
            programme_candidates.extend(seed_embedded_state_candidates)
            programme_candidates, seed_api_listing_removed = deduplicate_programme_candidates(programme_candidates)
            candidate_stats["dedupedRemoved"] = candidate_stats.get("dedupedRemoved", 0) + seed_api_listing_removed

        api_listing_metrics["attempted"] = bool(api_listing_metrics.get("attempted")) or bool(captured_seed_responses or seed_embedded_objects)
        api_listing_metrics["candidateCount"] = int(api_listing_metrics.get("candidateCount", 0)) + len(seed_api_listing_candidates) + len(seed_embedded_state_candidates)
        api_listing_metrics["embeddedStateCandidateCount"] = int(api_listing_metrics.get("embeddedStateCandidateCount", 0)) + len(seed_embedded_state_candidates)
        api_listing_metrics["capturedApiCandidateCount"] = int(api_listing_metrics.get("capturedApiCandidateCount", 0)) + len(seed_api_listing_candidates)
        api_listing_metrics["listingStateCandidateCount"] = int(api_listing_metrics.get("listingStateCandidateCount", 0)) + len(seed_embedded_state_candidates)
        api_listing_metrics["elapsedMs"] = int(api_listing_metrics.get("elapsedMs", 0)) + int(time.time() * 1000 - seed_api_listing_start_ms)

        if diagnostics.directDetailMode:
            programme_candidates, direct_candidate_added = (
                ensure_direct_detail_seed_candidate(
                    programme_candidates,
                    seed_url=url_str,
                    page_title=seed_h1 or seed_title,
                    page_type_reason=diagnostics.seedPageTypeReason,
                    page_type_confidence=(
                        diagnostics.seedPageClassifierConfidence
                    ),
                )
            )
            if direct_candidate_added:
                candidate_stats["fromAnchors"] = int(
                    candidate_stats.get("fromAnchors", 0)
                ) + 1
                warnings.append(
                    "Seed URL was treated as a direct programme detail page; "
                    "listing discovery is not required for this run."
                )

        discovery_mode = classify_crawl_discovery_mode(
            root_page_type=root_page_type,
            filtered_links=filtered_links,
            api_diags=api_diagnostics,
            forms=search_forms,
            inputs=search_inputs,
            buttons=search_buttons,
            embedded_json=embedded_json_hints,
            text_blocks=programme_text_blocks,
            programme_candidates=programme_candidates,
        )

        diagnostics.rootPageType = root_page_type
        diagnostics.discoveryMode = discovery_mode
        diagnostics.searchFormCount = len(search_forms)
        diagnostics.searchInputCount = len(search_inputs)
        diagnostics.filterSelectCount = sum(len(f.selects) for f in search_forms)
        diagnostics.buttonCount = len(search_buttons)
        diagnostics.capturedApiCount = len(api_diagnostics)
        diagnostics.capturedApiStrongCount = sum(
            1 for a in api_diagnostics
            if a.hasStrongSignal or a.programCount > 0 or a.score >= 45
        )
        diagnostics.embeddedJsonHintCount = len(embedded_json_hints)
        diagnostics.programmeTextBlockCount = len(programme_text_blocks)
        diagnostics.programmeCandidateCount = len(programme_candidates)
        diagnostics.programmeCandidatesFromAnchors = candidate_stats.get("fromAnchors", 0)
        diagnostics.programmeCandidatesFromApis = candidate_stats.get("fromApis", 0)
        diagnostics.programmeCandidatesFromTextBlocks = candidate_stats.get("fromTextBlocks", 0)
        diagnostics.programmeCandidatesDeduped = candidate_stats.get("dedupedRemoved", 0)
        diagnostics.totalSeedRenderTimeMs = int(time.time() * 1000 - start_ms)
        diagnostics.seedAcquisition.update({
            "captured_api_response_count": len(captured_seed_responses),
            "programme_like_content_detected": bool(
                programme_candidates
                or filtered_links
                or api_diagnostics
                or programme_text_blocks
                or diagnostics.seedPageType == "programme_detail"
            ),
            "terminal_outcome": (
                diagnostics.seedAcquisition.get("terminal_outcome")
                if diagnostics.seedAcquisition.get("terminal_outcome")
                in {"captcha_detected", "blocked_or_challenged", "empty_rendered_dom"}
                else "success"
            ),
        })

        debug_source_discovery = None
        debug_source_page_candidates: list[CrawlSourcePageCandidate] = []
        source_discovered_programme_candidates: list[CrawlProgrammeCandidate] = []
        source_discovered_next_sources: list[CrawlNextSourceCandidate] = []
        source_discovered_support_sources: list[CrawlSupportSourceCandidate] = []
        debug_next_source_candidates: list[CrawlNextSourceCandidate] = []
        debug_support_source_candidates: list[CrawlSupportSourceCandidate] = []
        candidate_quality_summary: Optional[CrawlProgrammeCandidateQualitySummary] = None
        seed_strong_programme_candidate_count = (
            count_healthy_seed_programme_candidates(programme_candidates)
        )
        should_run_source_discovery = bool(request.discover_sources)
        if diagnostics.directDetailMode:
            should_run_source_discovery = False

        if (
            request.discover_sources
            and seed_strong_programme_candidate_count
            >= HEALTHY_SEED_PROGRAMME_CANDIDATE_THRESHOLD
        ):
            should_run_source_discovery = False
            warnings.append(
                "Skipped broad source discovery because "
                f"{seed_strong_programme_candidate_count} strong programme "
                "candidates were already available from the seed/API capture "
                f"(healthy threshold={HEALTHY_SEED_PROGRAMME_CANDIDATE_THRESHOLD})."
            )

        if request.discover_sources and should_run_source_discovery:
            if runtime.discovery_budget_exhausted():
                mark_partial(
                    diagnostics=diagnostics,
                    warnings=warnings,
                    runtime=runtime,
                    stage="discovery",
                    reason="Discovery runtime budget exhausted before source discovery; returning partial seed analysis.",
                )
            else:
                try:
                    (
                        debug_source_discovery,
                        debug_source_page_candidates,
                        source_discovered_programme_candidates,
                        source_discovered_next_sources,
                        source_discovered_support_sources,
                    ) = await run_source_discovery(
                        context=context,
                        seed_page=page,
                        seed_url=url_str,
                        existing_seed_candidates=programme_candidates,
                        request=request,
                        warnings=warnings,
                        runtime=runtime,
                        debug_api_listing_candidates=debug_api_listing_candidates,
                        api_listing_metrics=api_listing_metrics,
                        debug_search_api_replay=debug_search_api_replay,
                        search_api_replay_metrics=search_api_replay_metrics,
                    )

                    diagnostics.sourceDiscoveryEnabled = True
                    diagnostics.sourceLinksScored = debug_source_discovery.sourceLinksScored if debug_source_discovery else 0
                    diagnostics.sourcePagesAnalysed = debug_source_discovery.sourcePagesAnalysed if debug_source_discovery else 0
                    diagnostics.sourcePagesWithCandidates = len([
                        s for s in debug_source_page_candidates
                        if s.analysed and s.discoveredProgrammeCandidateCount > 0
                    ])
                    diagnostics.sourceDiscoveryBestCandidateCount = (
                        debug_source_discovery.bestSourceProgrammeCandidateCount
                        if debug_source_discovery
                        else 0
                    )
                    diagnostics.sourceExpansionEnabled = (
                        debug_source_discovery.sourceExpansionEnabled
                        if debug_source_discovery
                        else False
                    )
                    diagnostics.sourceExpansionDepthUsed = (
                        debug_source_discovery.sourceExpansionDepthUsed
                        if debug_source_discovery
                        else 0
                    )
                    diagnostics.secondWaveSourcePagesAnalysed = (
                        debug_source_discovery.secondWaveSourcePagesAnalysed
                        if debug_source_discovery
                        else 0
                    )
                    diagnostics.sourcePagesAnalysed = (
                        debug_source_discovery.totalAnalysedSourcePages
                        if debug_source_discovery and debug_source_discovery.totalAnalysedSourcePages
                        else diagnostics.sourcePagesAnalysed
                    )

                    if runtime.discovery_budget_exhausted() and not diagnostics.partialResponse:
                        mark_partial(
                            diagnostics=diagnostics,
                            warnings=warnings,
                            runtime=runtime,
                            stage="source_expansion",
                            reason="Discovery runtime budget exhausted during source discovery; returning partial crawl diagnostics.",
                        )

                    seed_broad_links = []
                    if not runtime.discovery_budget_exhausted():
                        seed_broad_links = await collect_all_internal_links_for_classification(
                            page=page,
                            seed_url=url_str,
                            limit=min(500, request.max_source_links * 3),
                        )
                    elif "Skipped broad link classification because discovery runtime budget was exhausted." not in warnings:
                        warnings.append("Skipped broad link classification because discovery runtime budget was exhausted.")

                    for link in seed_broad_links:
                        text = link.get("text", "")
                        href = link.get("href", "")

                        nxt = build_next_source_candidate_from_link(
                            text=text,
                            url=href,
                            source_url=url_str,
                            discovered_from="seed",
                        )
                        if nxt:
                            debug_next_source_candidates.append(nxt)

                        sup = build_support_source_candidate_from_link(
                            text=text,
                            url=href,
                            source_url=url_str,
                        )
                        if sup:
                            debug_support_source_candidates.append(sup)

                    for src in debug_source_page_candidates:
                        debug_next_source_candidates.append(CrawlNextSourceCandidate(
                            url=src.url,
                            text=src.text,
                            sourceKind=src.sourceKind,
                            score=src.score,
                            reasons=src.reasons,
                            sourceUrl=url_str,
                            discoveredFrom="seed",
                        ))

                    debug_next_source_candidates.extend(source_discovered_next_sources)
                    debug_support_source_candidates.extend(source_discovered_support_sources)

                    if source_discovered_programme_candidates:
                        merged_candidates, removed = deduplicate_programme_candidates(
                            programme_candidates + source_discovered_programme_candidates
                        )
                        programme_candidates = merged_candidates
                        diagnostics.programmeCandidateCount = len(programme_candidates)
                        diagnostics.programmeCandidatesDeduped += removed
                        diagnostics.programmeCandidatesFromDiscoveredSources = len(source_discovered_programme_candidates)
                        diagnostics.discoveryMode = classify_crawl_discovery_mode(
                            root_page_type=root_page_type,
                            filtered_links=filtered_links,
                            api_diags=api_diagnostics,
                            forms=search_forms,
                            inputs=search_inputs,
                            buttons=search_buttons,
                            embedded_json=embedded_json_hints,
                            text_blocks=programme_text_blocks,
                            programme_candidates=programme_candidates,
                        )

                    debug_next_source_candidates = dedupe_next_source_candidates(debug_next_source_candidates)
                    debug_support_source_candidates = dedupe_support_source_candidates(debug_support_source_candidates)
                    diagnostics.nextSourceCandidateCount = len(debug_next_source_candidates)
                    diagnostics.supportSourceCandidateCount = len(debug_support_source_candidates)
                    diagnostics.nextSourceCandidatesFromDiscoveredSources = len(source_discovered_next_sources)
                    diagnostics.supportCandidatesFromDiscoveredSources = len(source_discovered_support_sources)
                    diagnostics.secondWaveSourcePagesWithCandidates = len([
                        s for s in debug_source_page_candidates
                        if s.analysed
                        and s.analysisWave == 2
                        and s.discoveredProgrammeCandidateCount > 0
                    ])
                    second_wave_source_urls = {
                        normalise_crawl_url(s.url)
                        for s in debug_source_page_candidates
                        if s.analysed and s.analysisWave == 2
                    }
                    diagnostics.programmeCandidatesFromSecondWave = len([
                        c for c in source_discovered_programme_candidates
                        if normalise_crawl_url(getattr(c, "sourceUrl", "")) in second_wave_source_urls
                    ])
                    diagnostics.nextSourceCandidatesAfterExpansion = len(debug_next_source_candidates)

                    if diagnostics.programmeCandidateCount == 0 and diagnostics.nextSourceCandidateCount > 0:
                        diagnostics.discoveryMode = "source_pages_discovered_no_programme_candidates"

                except Exception as e:
                    warnings.append(f"Source discovery failed/skipped: {str(e)[:160]}")

        diagnostics.nonAwardShortCourseRejectedCount = (
            annotate_non_award_short_course_candidates(
                programme_candidates,
                allow_non_award_short_courses=bool(
                    request.include_non_award_short_courses
                ),
            )
        )
        full_page_candidate_count = len(programme_candidates)
        programme_candidates, candidate_quality_summary = normalize_final_programme_candidates_for_phase2(
            programme_candidates
        )
        diagnostics.pageType = root_page_type
        diagnostics.compactionStrategy = (
            "full_rendered_dom_anchors_api_and_text_blocks_no_markdown_truncation"
        )
        diagnostics.chunkCount = 1
        diagnostics.candidatesBeforeCompaction = full_page_candidate_count
        diagnostics.candidatesAfterFullPageDiscovery = len(programme_candidates)
        diagnostics.candidatesLostToCompaction = 0
        try:
            diagnostics.rawMarkdownChars = int(
                await page.evaluate(
                    "() => ((document.body && document.body.innerText) || '').length"
                )
            )
        except Exception:
            diagnostics.rawMarkdownChars = 0
        diagnostics.compactedMarkdownChars = diagnostics.rawMarkdownChars
        diagnostics.programmeCandidateCount = len(programme_candidates)
        diagnostics.discoveredProgrammeCount = len(programme_candidates)
        diagnostics.debugProgrammeCandidateCount = len(programme_candidates)
        diagnostics.phase1CandidateCount = len(programme_candidates)

        final_candidate_counts = compute_programme_candidate_diagnostic_counts(programme_candidates)
        diagnostics.uniqueProgrammeUrls = final_candidate_counts["uniqueProgrammeUrls"]
        diagnostics.uniqueProgrammeNames = final_candidate_counts["uniqueProgrammeNames"]
        diagnostics.academicYearVariantCount = final_candidate_counts["academicYearVariantCount"]
        diagnostics.campusVariantCount = final_candidate_counts["campusVariantCount"]
        diagnostics.finalCandidateCount = final_candidate_counts["finalCandidateCount"]

        final_from_anchors = sum(
            1 for c in programme_candidates
            if (c.source or "").lower() == "anchor"
        )
        final_from_apis = sum(
            1 for c in programme_candidates
            if (c.source or "").lower() == "api"
        )
        final_from_text_blocks = sum(
            1 for c in programme_candidates
            if (c.source or "").lower() == "text_block"
        )
        final_from_discovered_sources = sum(
            1 for c in programme_candidates
            if candidate_is_from_discovered_source(c, url_str)
        )

        candidate_quality_summary.fromAnchors = final_from_anchors
        candidate_quality_summary.fromApis = final_from_apis
        candidate_quality_summary.fromTextBlocks = final_from_text_blocks
        candidate_quality_summary.fromDiscoveredSources = final_from_discovered_sources

        diagnostics.finalProgrammeCandidatesFromAnchors = final_from_anchors
        diagnostics.finalProgrammeCandidatesFromApis = final_from_apis
        diagnostics.finalProgrammeCandidatesFromTextBlocks = final_from_text_blocks
        diagnostics.finalProgrammeCandidatesFromDiscoveredSources = final_from_discovered_sources

        diagnostics.programmeCandidatesWithDirectProgrammeUrls = candidate_quality_summary.directProgrammeUrls
        diagnostics.programmeCandidatesWithApiRecords = candidate_quality_summary.apiProgrammeRecords
        diagnostics.programmeCandidatesWithRedirectUrls = candidate_quality_summary.redirectUrls
        diagnostics.programmeCandidatesWithResolvedUrls = candidate_quality_summary.resolvedUrls
        diagnostics.programmeCandidatesWithSubjectUrls = candidate_quality_summary.subjectUrlLeaks
        diagnostics.programmeCandidatesWithSupportUrls = candidate_quality_summary.supportUrlLeaks
        diagnostics.programmeCandidatesWithMediaUrls = candidate_quality_summary.mediaUrlLeaks
        diagnostics.programmeCandidatesWithNewsUrls = candidate_quality_summary.newsUrlLeaks
        diagnostics.programmeCandidatesWithSuspiciousUrls = candidate_quality_summary.suspiciousUrls
        diagnostics.programmeCandidatesReadyForPhase2 = candidate_quality_summary.readyForPhase2
        diagnostics.programmeCandidatesNeedingReview = candidate_quality_summary.needsReview
        diagnostics.apiListingCandidateExtractionAttempted = bool(api_listing_metrics.get("attempted")) or bool(debug_api_listing_candidates)
        diagnostics.apiListingCandidateCount = int(api_listing_metrics.get("candidateCount", 0))
        diagnostics.apiListingRecordsScanned = int(api_listing_metrics.get("recordsScanned", 0))
        diagnostics.apiListingRecordsRejected = int(api_listing_metrics.get("recordsRejected", 0))
        diagnostics.apiListingSourcesScanned = int(api_listing_metrics.get("sourcesScanned", 0))
        diagnostics.apiListingStrongSourcesScanned = int(api_listing_metrics.get("strongSourcesScanned", 0))
        diagnostics.embeddedStateCandidateCount = int(api_listing_metrics.get("embeddedStateCandidateCount", 0))
        diagnostics.capturedApiCandidateCount = int(api_listing_metrics.get("capturedApiCandidateCount", 0))
        diagnostics.listingStateCandidateCount = int(api_listing_metrics.get("listingStateCandidateCount", 0))
        diagnostics.apiListingCandidateExtractionMs = int(api_listing_metrics.get("elapsedMs", 0))
        diagnostics.searchApiReplayEnabled = bool(getattr(request, "replay_search_apis", True))
        diagnostics.searchApiReplayAttempted = bool(search_api_replay_metrics.get("attempted"))
        diagnostics.searchApiTemplatesDiscovered = int(search_api_replay_metrics.get("templatesDiscovered", 0))
        diagnostics.searchApiUrlsReplayed = int(search_api_replay_metrics.get("urlsReplayed", 0))
        diagnostics.searchApiReplaySucceeded = int(search_api_replay_metrics.get("succeeded", 0))
        diagnostics.searchApiReplayFailed = int(search_api_replay_metrics.get("failed", 0))
        diagnostics.searchApiReplayCandidateCount = int(search_api_replay_metrics.get("candidateCount", 0))
        diagnostics.searchApiReplayRecordsScanned = int(search_api_replay_metrics.get("recordsScanned", 0))
        diagnostics.searchApiReplayRecordsRejected = int(search_api_replay_metrics.get("recordsRejected", 0))
        diagnostics.searchApiReplayMs = int(search_api_replay_metrics.get("elapsedMs", 0))
        universal_job.set_phase(
            "pagination"
            if debug_next_source_candidates
            else "detail"
            if request.extract_details or diagnostics.directDetailMode
            else "validation",
            "candidate queues prepared",
        )
        populate_universal_job_queues(
            universal_job,
            seed_url=url_str,
            seed_classification=seed_page_classification,
            candidates=programme_candidates,
            next_sources=debug_next_source_candidates,
            support_sources=debug_support_source_candidates,
        )
        update_universal_diagnostics_from_job(diagnostics, universal_job)
        diagnostics.listingCandidatesFound = len(programme_candidates)
        diagnostics.finalCandidatesFound = diagnostics.finalCandidateCount
        diagnostics.paginationDetected = len(debug_next_source_candidates)
        diagnostics.paginationSkipped = (
            len(debug_next_source_candidates)
            if not request.discover_sources
            else 0
        )
        diagnostics.paginationSummary = summarize_pagination_states(
            diagnostics.paginationStates,
            configured_page_limit=MAX_PAGINATION_PAGES,
            detected_count=diagnostics.paginationDetected,
            discovered_count=len(programme_candidates),
        )
        diagnostics.enrichmentPagesQueued = len(debug_support_source_candidates)

        detail_summary = None
        detail_diagnostics: list[CrawlDetailExtractionDiagnostic] = []
        extracted_programmes: list[ExtractedProgram] = []
        extracted_catalog_rows: list[CatalogCourseRow] = []
        model_used = OPENROUTER_MODEL
        seed_extraction_debug: dict = {}

        diagnostics.normalExtractionAttempted = True
        diagnostics.detailExtractionAttempted = False
        diagnostics.finalOutputSource = (
            "seed_listing_plus_depth_one"
            if request.extract_details
            else "seed_listing_model_extraction"
        )
        try:
            (
                extracted_programmes,
                extracted_catalog_rows,
                model_used,
                model_warnings,
                seed_extraction_debug,
            ) = await run_normal_seed_extraction_from_crawl_page(
                page=page,
                seed_url=url_str,
                page_type=root_page_type,
                extraction_mode=extraction_mode,
                filtered_links=filtered_links,
                api_diagnostics=api_diagnostics,
            )
            diagnostics.rawMarkdownChars = max(
                diagnostics.rawMarkdownChars,
                int(seed_extraction_debug.get("markdownChars", 0)),
            )
            warnings.extend(model_warnings or [])
            if request.debug:
                warnings.extend(
                    (
                        seed_extraction_debug.get("catalog") or {}
                    ).get("parserWarnings") or []
                )
            diagnostics.normalExtractionSucceeded = bool(
                extracted_catalog_rows
                if extraction_mode == "catalog"
                else extracted_programmes
            )
        except Exception as exc:
            diagnostics.normalExtractionSucceeded = False
            diagnostics.finalOutputSource = (
                "seed_listing_plus_depth_one_fallback"
                if request.extract_details
                else "seed_listing_model_extraction_failed"
            )
            warnings.append(
                "Normal seed/listing extraction returned no final rows: "
                f"{str(exc)[:300]}"
            )

        extracted_programmes, rejected_base_programmes = (
            filter_generic_depth_one_records(
                extracted_programmes,
                allow_non_award_short_courses=bool(
                    request.include_non_award_short_courses
                ),
            )
        )
        extracted_catalog_rows, rejected_base_catalog_rows = (
            filter_generic_depth_one_records(
                extracted_catalog_rows,
                allow_non_award_short_courses=bool(
                    request.include_non_award_short_courses
                ),
            )
        )
        rejected_base_rows = (
            rejected_base_programmes + rejected_base_catalog_rows
        )
        if rejected_base_rows:
            warnings.append(
                f"Rejected {rejected_base_rows} generic/non-programme base "
                "row(s) before Depth-1 enrichment."
            )

        (
            extracted_programmes,
            extracted_catalog_rows,
        ) = finalize_normal_extraction_rows(
            extract_details=bool(request.extract_details),
            extraction_mode=extraction_mode,
            extracted_programmes=extracted_programmes,
            extracted_catalog_rows=extracted_catalog_rows,
            candidates=programme_candidates,
            diagnostics=diagnostics,
            warnings=warnings,
            allow_non_award_short_courses=bool(
                request.include_non_award_short_courses
            ),
        )

        if request.extract_details:
            diagnostics.detailExtractionEnabled = True
            diagnostics.detailExtractionAttempted = True
            diagnostics.finalOutputSource = "seed_listing_plus_depth_one"

            ready_candidates = [
                c for c in programme_candidates
                if is_depth_one_eligible(
                    c,
                    allow_non_award_short_courses=bool(
                        request.include_non_award_short_courses
                    ),
                ).eligible
            ]

            diagnostics.detailReadyCandidatesAvailable = len(ready_candidates)

            if not ready_candidates:
                warnings.append(
                    "Detail extraction requested, but no ready programme candidates were available."
                )

            universal_job.set_phase("detail", "starting detail extraction queue")
            update_universal_diagnostics_from_job(diagnostics, universal_job)
            (
                extracted_programmes,
                extracted_catalog_rows,
                detail_summary,
                detail_diagnostics,
            ) = await run_detail_extraction(
                context=context,
                candidates=programme_candidates,
                request=request,
                warnings=warnings,
                runtime=runtime,
                base_programmes=extracted_programmes,
                base_catalog_rows=extracted_catalog_rows,
            )
            universal_job.set_phase(
                "enrichment"
                if detail_summary.enrichmentPagesPlanned > 0
                else "validation",
                "detail extraction queue finished",
            )

            if detail_summary.detailPagesFailed > 0:
                warnings.append(
                    f"{detail_summary.detailPagesFailed} detail page(s) failed; "
                    "their seed/listing fallback rows were preserved."
                )
            if detail_summary.detailCompletionStatus == "partial":
                warnings.append(
                    (
                        "Depth-1 detail fields are partial because the runtime "
                        f"limit stopped detail work: {detail_summary.stoppedReason}."
                    )
                    if detail_summary.stoppedByRuntimeBudget
                    else (
                        "Depth-1 detail fields are partial: attempted "
                        f"{detail_summary.detailPagesAttempted} of "
                        f"{detail_summary.detailPagesPlanned} planned pages; "
                        "base rows were preserved."
                    )
                )
            if detail_summary.stoppedByRuntimeBudget:
                mark_partial(
                    diagnostics=diagnostics,
                    warnings=warnings,
                    runtime=runtime,
                    stage="detail_extraction",
                    reason=detail_summary.detailStopReason,
                )
            if (
                detail_summary.enrichmentEnabled
                and detail_summary.enrichmentPagesPlanned > 0
                and detail_summary.enrichmentCompletionStatus
                in {"partial", "skipped"}
            ):
                warnings.append(
                    "Depth-1 field enrichment was "
                    f"{detail_summary.enrichmentCompletionStatus}: parsed "
                    f"{detail_summary.enrichmentPagesParsed} of "
                    f"{detail_summary.enrichmentPagesPlanned} planned pages; "
                    "existing row fields were preserved."
                )

            diagnostics.detailPagesPlanned = detail_summary.detailPagesPlanned
            diagnostics.detailRunMode = detail_summary.detailRunMode
            diagnostics.detailCapRequested = detail_summary.detailCapRequested
            diagnostics.detailCapApplied = detail_summary.detailCapApplied
            diagnostics.requestMaxRuntimeMs = (
                detail_summary.requestMaxRuntimeMs
            )
            diagnostics.requestMaxDetailRuntimeMs = (
                detail_summary.requestMaxDetailRuntimeMs
            )
            diagnostics.modelCallCapRequested = (
                detail_summary.modelCallCapRequested
            )
            diagnostics.modelCallCapApplied = (
                detail_summary.modelCallCapApplied
            )
            diagnostics.detailStopReason = detail_summary.detailStopReason
            diagnostics.detailStopSource = detail_summary.detailStopSource
            diagnostics.eligibleDetailCandidateCount = (
                detail_summary.eligibleDetailCandidateCount
            )
            diagnostics.baseRowsCreated = detail_summary.baseRowsCreated
            diagnostics.baseFallbackRowsUsed = (
                detail_summary.baseFallbackRowsUsed
            )
            diagnostics.finalRowsReturned = detail_summary.finalRowsReturned
            diagnostics.rowsDroppedAfterCandidateDiscovery = (
                detail_summary.rowsDroppedAfterCandidateDiscovery
            )
            diagnostics.rowDropReasons = detail_summary.rowDropReasons
            diagnostics.rowPreservationStatus = (
                detail_summary.rowPreservationStatus
            )
            diagnostics.detailPagesSelected = detail_summary.detailPagesSelected
            diagnostics.detailPagesAttempted = detail_summary.detailPagesAttempted
            diagnostics.detailPagesSucceeded = detail_summary.detailPagesSucceeded
            diagnostics.detailPagesExtracted = detail_summary.detailPagesSucceeded
            diagnostics.detailPagesSkipped = detail_summary.detailPagesSkipped
            diagnostics.detailPagesFailed = detail_summary.detailPagesFailed
            diagnostics.nonAwardShortCourseRejectedCount = max(
                diagnostics.nonAwardShortCourseRejectedCount,
                detail_summary.nonAwardShortCourseRejectedCount,
            )
            diagnostics.detailSkippedReasons = detail_summary.detailSkippedReasons
            diagnostics.detailCompletionStatus = detail_summary.detailCompletionStatus
            diagnostics.depthOneReady = detail_summary.depthOneReady
            diagnostics.enrichmentEnabled = detail_summary.enrichmentEnabled
            diagnostics.enrichmentSkipped = detail_summary.enrichmentSkipped
            diagnostics.enrichmentSkippedReason = (
                detail_summary.enrichmentSkippedReason
            )
            diagnostics.enrichmentPagesPlanned = detail_summary.enrichmentPagesPlanned
            diagnostics.enrichmentPagesRendered = detail_summary.enrichmentPagesRendered
            diagnostics.enrichmentPagesParsed = detail_summary.enrichmentPagesParsed
            diagnostics.enrichmentPagesSkipped = detail_summary.enrichmentPagesSkipped
            diagnostics.enrichmentCompletionStatus = (
                detail_summary.enrichmentCompletionStatus
            )
            diagnostics.enrichmentCandidatesFound = (
                detail_summary.enrichmentCandidatesFound
            )
            diagnostics.enrichmentCandidatesAccepted = (
                detail_summary.enrichmentCandidatesAccepted
            )
            diagnostics.enrichmentCandidatesRejected = (
                detail_summary.enrichmentCandidatesRejected
            )
            diagnostics.enrichmentCandidateTypes = (
                detail_summary.enrichmentCandidateTypes
            )
            diagnostics.enrichmentRejectReasons = (
                detail_summary.enrichmentRejectReasons
            )
            diagnostics.enrichmentConfidence = (
                detail_summary.enrichmentConfidence
            )
            diagnostics.enrichmentSelectionReasons = (
                detail_summary.enrichmentSelectionReasons
            )
            diagnostics.enrichmentRulesExtracted = (
                detail_summary.enrichmentRulesExtracted
            )
            diagnostics.enrichmentRulesMatched = (
                detail_summary.enrichmentRulesMatched
            )
            diagnostics.enrichmentFieldsFilled = (
                detail_summary.enrichmentFieldsFilled
            )
            diagnostics.detailTotalRenderTimeMs = detail_summary.totalDetailRenderTimeMs
            diagnostics.detailTotalMarkdownChars = detail_summary.totalMarkdownChars
            diagnostics.detailTotalTaskElapsedMs = detail_summary.detailTotalTaskElapsedMs
            diagnostics.detailTotalRenderElapsedMs = detail_summary.detailTotalRenderElapsedMs
            diagnostics.detailTotalAccordionExpansionElapsedMs = detail_summary.detailTotalAccordionExpansionElapsedMs
            diagnostics.detailTotalModelElapsedMs = detail_summary.detailTotalModelElapsedMs
            diagnostics.detailTotalParseElapsedMs = detail_summary.detailTotalParseElapsedMs
            diagnostics.detailTotalCompactionElapsedMs = detail_summary.detailTotalCompactionElapsedMs
            diagnostics.detailTotalFieldEnrichmentElapsedMs = detail_summary.detailTotalFieldEnrichmentElapsedMs
            diagnostics.detailTotalFieldEnrichmentModelElapsedMs = detail_summary.detailTotalFieldEnrichmentModelElapsedMs
            diagnostics.modelCallsAttempted = detail_summary.modelCallsAttempted
            diagnostics.modelCallsSkippedBudget = detail_summary.modelCallsSkippedBudget
            diagnostics.fatalErrors = detail_summary.fatalErrors
            diagnostics.recoverableErrors = detail_summary.recoverableErrors
            diagnostics.detailPageCrashCount = detail_summary.detailPageCrashCount
            diagnostics.detailRenderTimeoutCount = (
                detail_summary.detailRenderTimeoutCount
            )
            diagnostics.detailModelFailureCount = (
                detail_summary.detailModelFailureCount
            )
            diagnostics.detailJsonParseFailureCount = (
                detail_summary.detailJsonParseFailureCount
            )
            diagnostics.browserRestartCount = detail_summary.browserRestartCount
            diagnostics.detailRetriesAttempted = (
                detail_summary.detailRetriesAttempted
            )
            diagnostics.detailRetriesSucceeded = (
                detail_summary.detailRetriesSucceeded
            )
            diagnostics.requestPacing = detail_summary.requestPacing
            diagnostics.failedStage = detail_summary.failedStage
            diagnostics.failedTaskUrl = detail_summary.failedTaskUrl
            diagnostics.finalOutputSource = "depth_one_detail_merge"

        if root_page_type == "detail":
            if is_probable_homepage_url(url_str):
                warnings.append(
                    "Seed URL is homepage/root but page type detector returned detail; treating as broad seed for discovery diagnostics."
                )
            else:
                warnings.append(
                    "Seed URL appears to be a detail page, not a listing page. "
                    "Phase 1 link analysis can still run, but Depth-1 crawling will work best from a listing/category/search URL."
                )

        if diagnostics.linksAfterFiltering == 0 and diagnostics.searchFormCount > 0:
            warnings.append(
                "No programme anchor links passed filtering, but search/filter UI was detected. "
                "This page may require query/filter interaction before programme results appear."
            )

        if diagnostics.linksAfterFiltering == 0 and diagnostics.capturedApiStrongCount > 0:
            warnings.append(
                "No programme anchor links passed filtering, but relevant API responses were captured. "
                "Future phases should extract candidate URLs from captured API/JSON data."
            )

        if diagnostics.linksAfterFiltering == 0 and diagnostics.programmeTextBlockCount > 0:
            warnings.append(
                "No programme anchor links passed filtering, but programme-like text blocks were found. "
                "Future phases should support non-anchor card extraction."
            )

        if diagnostics.linksAfterFiltering > 0:
            junkish = [
                l for l in filtered_links
                if any(
                    bad in (l.get("href", "").lower() + " " + l.get("text", "").lower())
                    for bad in [
                        "why-study", "international-students", "fees-and-funding",
                        "student-support", "campus", "visit-us", "open-days",
                        "living-in-london"
                    ]
                )
            ]
            if len(junkish) >= max(2, len(filtered_links) // 2):
                warnings.append(
                    "Many filtered links look like generic study/support/campus pages. "
                    "Scoring may still be too broad for this seed URL."
                )

        if diagnostics.linksAfterFiltering > 0 and diagnostics.programmeCandidateCount == 0:
            warnings.append(
                "Links passed raw filtering, but none were strong enough to become programme candidates. "
                "This usually means the page contains category/support/admissions links rather than programme detail links."
            )

        if diagnostics.programmeCandidatesFromApis > 0 and diagnostics.programmeCandidatesFromAnchors == 0:
            warnings.append(
                "Programme candidates were found from captured API responses rather than page anchors. "
                "Future Phase 2 crawling should use API-derived candidate URLs for this site."
            )

        if diagnostics.programmeCandidatesFromAnchors > 0 and diagnostics.programmeCandidatesFromApis > 0:
            warnings.append(
                "Programme candidates were found from both anchors and APIs. "
                "Candidates have been deduplicated by URL/name before returning."
            )

        if diagnostics.programmeCandidateCount == 0 and diagnostics.capturedApiStrongCount > 0:
            warnings.append(
                "Strong API responses were captured, but no programme candidates were extracted from them. "
                "The API parser may need to support this site's JSON shape."
            )

        if request.discover_sources and debug_source_discovery:
            if debug_source_discovery.sourcePagesAnalysed == 0:
                warnings.append(
                    "Source discovery was enabled, but no discovered source pages met the analysis threshold."
                )

            if (
                debug_source_discovery.seedProgrammeCandidateCount == 0
                and debug_source_discovery.bestSourceProgrammeCandidateCount == 0
            ):
                warnings.append(
                    "No programme candidates were found on the seed page or analysed source pages. "
                    "Future phases may need sitemap discovery or search-form submission."
                )

            if debug_source_discovery.bestSourceUrl:
                warnings.append(
                    f"Best discovered source page: {debug_source_discovery.bestSourceUrl} "
                    f"({debug_source_discovery.bestSourceProgrammeCandidateCount} programme candidates)."
                )

        if request.discover_sources and diagnostics.nextSourceCandidateCount > 0:
            warnings.append(
                f"Discovered {diagnostics.nextSourceCandidateCount} next-source pages. "
                "These are not programme detail pages and were kept separate from programme candidates."
            )

        if request.discover_sources and diagnostics.programmeCandidateCount == 0 and diagnostics.nextSourceCandidateCount > 0:
            warnings.append(
                "No true programme candidates found yet, but source/intermediate pages were discovered. "
                "A later source-expansion pass may need to analyse these next-source pages."
            )

        if request.discover_sources and diagnostics.programmeCandidatesFromDiscoveredSources > 0:
            warnings.append(
                f"Merged {diagnostics.programmeCandidatesFromDiscoveredSources} true programme candidates from analysed source pages."
            )

        if request.discover_sources and request.expand_next_sources and diagnostics.sourceExpansionDepthUsed >= 2:
            warnings.append(
                f"Controlled second-hop source expansion analysed {diagnostics.secondWaveSourcePagesAnalysed} next-source pages."
            )

        if diagnostics.programmeCandidatesFromSecondWave > 0:
            warnings.append(
                f"Second-hop source expansion found {diagnostics.programmeCandidatesFromSecondWave} true programme candidates."
            )

        if (
            request.discover_sources
            and request.expand_next_sources
            and diagnostics.programmeCandidateCount == 0
            and diagnostics.nextSourceCandidateCount > 0
        ):
            warnings.append(
                "No true programme candidates found after controlled source expansion. "
                "Future phases may need sitemap discovery, search-form submission, or deeper source expansion."
            )

        if candidate_quality_summary and (
            request.debug or request.extract_details
        ):
            if candidate_quality_summary.readyForPhase2 > 0:
                warnings.append(
                    f"{candidate_quality_summary.readyForPhase2} programme candidates look ready for Phase 2 detail-page processing."
                )

            if candidate_quality_summary.needsReview > 0:
                warnings.append(
                    f"{candidate_quality_summary.needsReview} programme candidates need review before Phase 2 due to suspicious URL/kind flags."
                )

            if candidate_quality_summary.subjectUrlLeaks > 0:
                warnings.append(
                    "Some programme candidates appear to be subject/source URLs. They should not be used for Phase 2 until classification is fixed."
                )

            if candidate_quality_summary.supportUrlLeaks > 0:
                warnings.append(
                    "Some programme candidates appear to be support/enrichment URLs. They should not be used for Phase 2."
                )

            if candidate_quality_summary.redirectUrls > 0:
                warnings.append(
                    f"{candidate_quality_summary.redirectUrls} programme candidates used redirect wrapper URLs and were annotated with resolvedUrl when possible."
                )

        if request.extract_details:
            if detail_summary and detail_summary.detailRunMode == "capped":
                warnings.append(
                    "Depth-1 detail extraction applied the requested cap of "
                    f"{detail_summary.detailCapApplied} programme detail pages."
                )
            else:
                warnings.append(
                    "Depth-1 detail extraction ran in uncapped candidate mode."
                )

            if detail_summary:
                warnings.append(
                    f"Depth-1 attempted {detail_summary.attempted} detail pages and extracted {detail_summary.extracted} programme records."
                )

            if detail_summary and detail_summary.failed > 0:
                warnings.append(
                    f"{detail_summary.failed} detail pages failed or produced no programme record. Check debugDetailExtractions."
                )

        apply_candidate_frontend_semantics(
            programme_candidates,
            detail_diagnostics,
            allow_non_award_short_courses=bool(
                request.include_non_award_short_courses
            ),
        )
        update_runtime_diagnostics(diagnostics, runtime)

        if diagnostics.partialResponse:
            partial_warning = (
                "Partial response returned: "
                f"{diagnostics.partialReason or 'planned work was not fully attempted.'}"
            )
            if partial_warning not in warnings:
                warnings.append(partial_warning)

        normal_rows_before_parsing = int(
            seed_extraction_debug.get("rowsBeforeParsing", 0) or 0
        )
        normal_rows_after_parsing = int(
            seed_extraction_debug.get(
                "rowsAfterParsing",
                diagnostics.normalExtractionReturnedRows,
            )
            or 0
        )
        (
            extracted_programmes,
            extracted_catalog_rows,
            crawl_response_fields,
            terminal_fallback_info,
        ) = finalize_extraction_response(
            route_name="/crawl",
            handler_name="crawl",
            request_url=url_str,
            canonical_seed_url=canonical_seed_url,
            extraction_mode=extraction_mode,
            extract_details_requested=bool(request.extract_details),
            debug_requested=bool(request.debug),
            partial=diagnostics.partialResponse,
            extracted_programmes=extracted_programmes,
            extracted_catalog_rows=extracted_catalog_rows,
            candidates=programme_candidates,
            warnings=warnings,
            started_at=response_started_at,
            started_monotonic=runtime.started_at,
            normal_extraction_attempted=(
                diagnostics.normalExtractionAttempted
            ),
            normal_rows_before_parsing=normal_rows_before_parsing,
            normal_rows_after_parsing=normal_rows_after_parsing,
            candidate_discovery_attempted=(
                diagnostics.candidateDiscoveryAttempted
            ),
            candidate_count=len(programme_candidates),
            final_candidate_count=diagnostics.finalCandidateCount,
            candidate_fallback_rows_created=(
                diagnostics.candidateFallbackRowsCreated
            ),
            allow_non_award_short_courses=bool(
                request.include_non_award_short_courses
            ),
            base_rows_created=diagnostics.baseRowsCreated,
            detail_pages_planned=diagnostics.detailPagesPlanned,
            detail_pages_attempted=diagnostics.detailPagesAttempted,
            detail_pages_succeeded=diagnostics.detailPagesSucceeded,
            detail_rows_created=diagnostics.detailPagesExtracted,
            base_fallback_rows_used=diagnostics.baseFallbackRowsUsed,
            final_output_source=diagnostics.finalOutputSource,
        )
        diagnostics.normalExtractionAttempted = True
        diagnostics.normalExtractionReturnedRows = terminal_fallback_info[
            "normalExtractionReturnedRows"
        ]
        diagnostics.candidateFallbackRowsCreated = terminal_fallback_info[
            "candidateFallbackRowsCreated"
        ]
        diagnostics.candidateDiscoveryOnly = False
        diagnostics.finalOutputSource = terminal_fallback_info[
            "finalOutputSource"
        ]
        final_output_count = (
            len(extracted_catalog_rows)
            if extraction_mode == "catalog"
            else len(extracted_programmes)
            if extraction_mode == "audit"
            else 0
        )
        diagnostics.finalRowsReturned = final_output_count
        if not request.extract_details:
            diagnostics.baseRowsCreated = final_output_count
        if final_output_count > 0:
            diagnostics.rowPreservationStatus = "complete"
        final_rows_for_mode = (
            extracted_catalog_rows
            if extraction_mode == "catalog"
            else extracted_programmes
        )
        diagnostics.sourceProvenanceSummary = apply_universal_row_provenance(
            final_rows_for_mode,
            extraction_mode=extraction_mode,
            seed_url=url_str,
            candidates=programme_candidates,
            detail_diagnostics=detail_diagnostics,
            direct_detail_mode=diagnostics.directDetailMode,
            page_type_source=diagnostics.seedPageType or root_page_type,
        )
        update_universal_completeness(
            diagnostics,
            rows=final_rows_for_mode,
            extraction_mode=extraction_mode,
            expected_rows=None,
        )
        universal_job.field_coverage = dict(diagnostics.fieldsCoverage or {})
        universal_job.final_rows = [
            _record_to_dict(row) for row in final_rows_for_mode[:100]
        ]
        universal_job.diagnostics["completionStatus"] = (
            diagnostics.completionStatus
        )
        universal_job.diagnostics["completionReasons"] = list(
            diagnostics.completionReasons
        )
        universal_job.diagnostics["sourceProvenanceSummary"] = dict(
            diagnostics.sourceProvenanceSummary or {}
        )
        job_terminal_status = (
            "complete"
            if diagnostics.completionStatus == "complete"
            else "failed"
            if diagnostics.completionStatus == "failed"
            else "partial"
        )
        universal_job.complete(
            job_terminal_status
        )
        update_universal_diagnostics_from_job(diagnostics, universal_job)
        frontend_diagnostics = build_frontend_diagnostics(
            extract_details=bool(request.extract_details),
            candidates=programme_candidates,
            diagnostics=diagnostics,
            final_output_count=final_output_count,
            warnings=warnings,
        )

        response_rejected_links = rejected_links[:300]
        response_source_page_candidates = debug_source_page_candidates[: request.max_source_links]
        response_next_source_candidates = debug_next_source_candidates[:200]
        response_support_source_candidates = debug_support_source_candidates[:200]
        response_programme_candidates = (
            programme_candidates if request.debug else []
        )
        response_detail_diagnostics = (
            detail_diagnostics if request.debug else []
        )
        response_api_listing_candidates = debug_api_listing_candidates[:100]
        response_search_api_replay = debug_search_api_replay[:100]

        if request.debug and request.compact_debug_on_partial:
            (
                response_rejected_links,
                response_source_page_candidates,
                response_next_source_candidates,
                response_support_source_candidates,
                response_programme_candidates,
                response_detail_diagnostics,
                response_api_listing_candidates,
                response_search_api_replay,
            ) = compact_debug_arrays_for_partial_response(
                diagnostics=diagnostics,
                debug_rejected_links=response_rejected_links,
                debug_source_page_candidates=response_source_page_candidates,
                debug_next_source_candidates=response_next_source_candidates,
                debug_support_source_candidates=response_support_source_candidates,
                debug_programme_candidates=response_programme_candidates,
                debug_detail_extractions=response_detail_diagnostics,
                debug_api_listing_candidates=response_api_listing_candidates,
                debug_search_api_replay=response_search_api_replay,
            )

        return CrawlResponse(
            seedUrl=url_str,
            programmeCandidates=response_programme_candidates,
            discoveredProgrammeCount=len(programme_candidates),
            debugProgrammeCandidateCount=len(programme_candidates),
            phase1CandidateCount=len(programme_candidates),
            diagnostics=diagnostics,
            warnings=warnings,
            modelUsed=model_used,
            source=(
                "depth-1 partial response"
                if diagnostics.partialResponse
                else "depth-1 crawl and detail extraction"
                if request.extract_details
                else "seed/listing candidate fallback"
                if diagnostics.finalOutputSource
                in {
                    "candidate_fallback_rows",
                    "terminal_candidate_fallback_rows",
                }
                else "seed/listing model extraction"
            ),
            debug=request.debug,
            partialReason=diagnostics.partialReason,
            depthOneStatus=frontend_diagnostics.depthOneStatus,
            depthOneStatusReason=frontend_diagnostics.depthOneStatusReason,
            depthOneReady=frontend_diagnostics.depthOneReady,
            frontendDiagnostics=frontend_diagnostics,
            debugFilteredLinks=filtered_links if request.debug else [],
            debugRejectedLinks=(
                response_rejected_links if request.debug else []
            ),
            debugSearchForms=search_forms[:20] if request.debug else [],
            debugInputs=search_inputs[:100] if request.debug else [],
            debugButtons=search_buttons[:100] if request.debug else [],
            debugCapturedApis=api_diagnostics[:25] if request.debug else [],
            debugEmbeddedJsonHints=(
                embedded_json_hints[:20] if request.debug else []
            ),
            debugProgrammeTextBlocks=(
                programme_text_blocks[:50] if request.debug else []
            ),
            debugProgrammeCandidates=(
                response_programme_candidates if request.debug else []
            ),
            debugProgrammeCandidateQuality=(
                candidate_quality_summary if request.debug else None
            ),
            debugDetailExtraction=detail_summary if request.debug else None,
            debugDetailExtractions=response_detail_diagnostics,
            debugApiListingCandidates=(
                response_api_listing_candidates if request.debug else []
            ),
            debugSearchApiReplay=(
                response_search_api_replay if request.debug else []
            ),
            debugSourceDiscovery=(
                debug_source_discovery if request.debug else None
            ),
            debugSourcePageCandidates=(
                response_source_page_candidates if request.debug else []
            ),
            debugNextSourceCandidates=(
                response_next_source_candidates if request.debug else []
            ),
            debugSupportSourceCandidates=(
                response_support_source_candidates if request.debug else []
            ),
            **crawl_response_fields,
        )

    except PlaywrightTimeoutError:
        if request.return_partial_on_timeout and not request.fail_fast_on_seed_timeout:
            diagnostics.recoverableErrors.append({
                "stage": "seed_render",
                "url": url_str,
                "error": "Seed page render timed out.",
                "retrying": False,
            })
            diagnostics.failedStage = "seed_render"
            diagnostics.failedTaskUrl = url_str
            return build_empty_partial_crawl_response(
                seed_url=url_str,
                canonical_seed_url=canonical_seed_url,
                extraction_mode=extraction_mode,
                diagnostics=diagnostics,
                warnings=warnings,
                runtime=runtime,
                stage="seed_render",
                reason="Seed page render timed out; returning partial crawl diagnostics instead of failing.",
                model_used=OPENROUTER_MODEL,
                extract_details=bool(request.extract_details),
                debug_requested=bool(request.debug),
                started_at=response_started_at,
            )

        raise HTTPException(
            status_code=504,
            detail="Seed page render timed out during crawl link analysis.",
        )

    except Exception as e:
        diagnostics.fatalErrors.append({
            "stage": diagnostics.failedStage or "crawl",
            "url": diagnostics.failedTaskUrl or url_str,
            "error": str(e)[:500],
        })
        diagnostics.failedStage = diagnostics.failedStage or "crawl"
        diagnostics.failedTaskUrl = diagnostics.failedTaskUrl or url_str
        if request.return_partial_on_timeout:
            return build_empty_partial_crawl_response(
                seed_url=url_str,
                canonical_seed_url=canonical_seed_url,
                extraction_mode=extraction_mode,
                diagnostics=diagnostics,
                warnings=warnings,
                runtime=runtime,
                stage=diagnostics.failedStage,
                reason=(
                    "Crawl encountered an unrecoverable backend error but "
                    f"returned structured diagnostics: {str(e)[:200]}"
                ),
                model_used=OPENROUTER_MODEL,
                extract_details=bool(request.extract_details),
                debug_requested=bool(request.debug),
                started_at=response_started_at,
            )
        raise HTTPException(
            status_code=502,
            detail=f"Crawl link analysis failed: {str(e)[:200]}",
        )

    finally:
        if page:
            try:
                await page.close()
            except Exception:
                pass

        if context:
            try:
                await context.close()
            except Exception:
                pass
