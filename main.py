"""
UniScrape Backend - main.py v3.0
Renders JavaScript-heavy university pages using Playwright.

New in v3.0:
- Network request capture: intercepts XHR/fetch responses during page load
  to find hidden JSON course/programme APIs
- Pagination detection and auto-navigation through numbered pages
- All existing v2.2 behaviour preserved (cards, links, scroll, expand, etc.)

Endpoint: POST /render
"""

import asyncio
import json
import os
import re
import time

import httpx
from contextlib import asynccontextmanager
from typing import List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, HttpUrl
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError


# ---------------------------------------------------------------------------
# Server-side extraction / model configuration
# ---------------------------------------------------------------------------

SHARED_PASSWORD      = os.environ.get("SHARED_PASSWORD", "")
OPENROUTER_API_KEY   = os.environ.get("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL     = os.environ.get("OPENROUTER_MODEL") or "deepseek/deepseek-chat-v3-0324:free"
OPENROUTER_URL       = "https://openrouter.ai/api/v1/chat/completions"
MAX_EXTRACTION_CHARS = 80_000

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

ALLOWED_ORIGINS = [
    "https://www.uniscrape.com",
    "https://uniscrape.com",
]
ALLOWED_ORIGIN_REGEX = r"http://localhost(:\d+)?"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

NAVIGATION_TIMEOUT_MS   = 30_000
NETWORK_IDLE_TIMEOUT_MS = 15_000
POST_LOAD_WAIT_MS       = 2_000
POST_SCROLL_WAIT_MS     = 800
POST_CLICK_WAIT_MS      = 1_500

MAX_LINKS               = 1000
MAX_PROGRAM_LINKS       = 300
MAX_PROGRAM_CARDS       = 300
MAX_CAPTURED_RESPONSES  = 20   # max network responses to keep
MAX_RESPONSE_BODY_CHARS = 80_000
MAX_PAGINATION_PAGES    = 5    # max extra pages to follow during pagination

# URL patterns that suggest a network response may contain course/programme data
CAPTURE_URL_PATTERNS = re.compile(
    r"(search|course|courses|programme|programmes|program|programs|"
    r"study|api|json|catalogue|catalog|results|listing|fetch|query|"
    r"undergraduate|postgraduate|degree|find|browse)",
    re.IGNORECASE,
)

# URL patterns to always skip when capturing (analytics, tracking, assets)
CAPTURE_SKIP_PATTERNS = re.compile(
    r"(google-analytics|googletagmanager|facebook\.com|twitter\.com|"
    r"linkedin\.com|doubleclick|hotjar|segment\.io|cloudflareinsights|"
    r"\.css(\?|$)|\.woff2?(\?|$)|\.png(\?|$)|\.jpg(\?|$)|\.gif(\?|$)|"
    r"\.svg(\?|$)|cookie|privacy|gdpr|login|logout|signin|signup|"
    r"analytics|tracking|beacon|pixel|impression)",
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


# ---------------------------------------------------------------------------
# Playwright browser lifecycle
# ---------------------------------------------------------------------------

_playwright = None
_browser    = None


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
    version="4.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    allow_methods=["POST", "GET", "OPTIONS"],
    allow_headers=["*"],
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
    password: str = ""
    debug: bool = False


class ExtractedProgram(BaseModel):
    name: str = ""
    url: str = ""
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
    entry_gre: str = ""
    entry_gmat: str = ""
    entry_work_experience: str = ""
    rec_letter: str = ""
    personal_statement: str = ""
    portfolio: str = ""
    interview: str = ""
    narrow_subject: str = ""
    broad_subject: str = ""


class ExtractResponse(BaseModel):
    programs: List[ExtractedProgram] = Field(default_factory=list)
    programCount: int = 0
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


# ---------------------------------------------------------------------------
# Network capture helpers
# ---------------------------------------------------------------------------

def should_capture_response(url: str, content_type: str) -> bool:
    """Decide whether a network response is worth inspecting."""
    if CAPTURE_SKIP_PATTERNS.search(url):
        return False
    is_json_type = "json" in content_type or "javascript" in content_type
    is_text_type = "text" in content_type
    url_looks_relevant = bool(CAPTURE_URL_PATTERNS.search(url))
    return (is_json_type or (is_text_type and url_looks_relevant))


def score_captured_body(url: str, body: str) -> tuple[int, bool]:
    """
    Score a captured response body for program-data relevance.
    Returns (score, has_strong_signal).
    High score = likely contains course/programme records.
    """
    score = 0
    lower_body = body.lower()
    lower_url = url.lower()

    # URL signals
    for kw in ["course", "programme", "program", "search", "api", "study", "degree"]:
        if kw in lower_url:
            score += 8

    # Body content signals
    program_hits = sum(1 for kw in [
        "coursetitle", "programmetitle", "programname", "coursename",
        "displayname", "awardtitle", "moduletitle",
        '"title"', '"name"', '"url"', '"link"',
    ] if kw in lower_body)
    score += program_hits * 5

    # Structural signals - arrays of objects suggest data API
    array_count = lower_body.count('"},{')
    score += min(array_count * 3, 30)

    # Degree abbreviation hits in body
    for abbr in ["bsc", "msc", "phd", "mba", "ba ", "ma ", "llb", "beng"]:
        if abbr in lower_body:
            score += 10

    # Penalise pure HTML responses
    if lower_body.strip().startswith("<!doctype") or lower_body.strip().startswith("<html"):
        score -= 20

    has_strong_signal = score >= 30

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


def normalise_level(raw: str) -> str:
    """Map raw level strings to our standard level values."""
    lower = raw.lower()
    if any(x in lower for x in ["bsc", "ba ", "beng", "bba", "llb", "bachelor", "undergraduate", "ug"]):
        return "Bachelor's"
    if any(x in lower for x in ["msc", "ma ", "mba", "meng", "mres", "mphil", "llm", "pgdip", "pgcert",
                                 "postgraduate diploma", "postgraduate certificate", "master", "postgrad", "pg"]):
        return "Master's"
    if any(x in lower for x in ["phd", "dphil", "dba", "doctorate", "doctoral"]):
        return "PhD / Doctorate"
    if any(x in lower for x in ["foundation", "access"]):
        return "Foundation"
    if any(x in lower for x in ["diploma", "certificate", "hnd", "hnc"]):
        return "Certificate / Diploma"
    return ""


# ---------------------------------------------------------------------------
# Extraction helpers
# ---------------------------------------------------------------------------

def build_extraction_markdown(render_data: RenderResponse, source_url: str) -> str:
    """
    Build extraction markdown from RenderResponse data.

    Priority order:
    1. Captured APIs with strong signal or extracted program records
    2. Program cards
    3. Program links
    4. Visible rendered text
    5. Rendered HTML stripped to plain text
    """
    parts: list[str] = []
    parts.append(f"# University program data\n\nSource: {source_url}\n")

    # Priority 1: Captured API data
    strong_apis = [
        api for api in render_data.capturedApis
        if api.hasStrongSignal or api.score >= 30 or api.programCount > 0
    ]
    strong_apis.sort(key=lambda api: api.score, reverse=True)

    if strong_apis:
        parts.append("# Network-captured course API data\n")
        parts.append("These JSON/text responses were captured by the browser while the page loaded.")
        parts.append("Treat them as the highest-priority source of programme/course records.\n")

        for i, api in enumerate(strong_apis[:5], start=1):
            parts.append(f"## Captured API {i}")
            parts.append(f"Endpoint: {api.endpointUrl}")
            parts.append(f"Score: {api.score}")
            parts.append(f"Strong signal: {'yes' if api.hasStrongSignal else 'no'}")

            if api.programs:
                parts.append(f"\n### Extracted program records ({len(api.programs)} found)\n")
                for prog in api.programs[:300]:
                    lines = ["#### Program", f"Name: {prog.name}"]
                    if prog.level:
                        lines.append(f"Level: {prog.level}")
                    if prog.url:
                        lines.append(f"URL: {prog.url}")
                    for key, value in (prog.extra or {}).items():
                        if value:
                            lines.append(f"{key}: {value}")
                    parts.append("\n".join(lines))
            elif api.bodyPreview:
                parts.append(f"\n### Raw body preview\n```json\n{api.bodyPreview}\n```\n")

    # Priority 2: Program cards
    if render_data.programCards:
        card_blocks = ["# Grouped program cards\n"]
        seen_cards: set[str] = set()
        for card in render_data.programCards[:300]:
            key = (card.url or card.title or card.text[:120]).lower()
            if not key or key in seen_cards:
                continue
            seen_cards.add(key)
            lines = ["## Program card"]
            if card.title:
                lines.append(f"Title: {card.title}")
            if card.url:
                lines.append(f"URL: {card.url}")
            if card.text:
                lines.append("Text:")
                lines.append(card.text[:2500])
            card_blocks.append("\n".join(lines))
        if len(card_blocks) > 1:
            parts.append("\n\n".join(card_blocks))

    # Priority 3: Program links
    if render_data.programLinks:
        link_lines = ["# Likely program links\n"]
        seen_links: set[str] = set()
        for link in render_data.programLinks[:300]:
            key = f"{link.text}|{link.href}".lower()
            if not link.text or key in seen_links:
                continue
            seen_links.add(key)
            if link.href:
                link_lines.append(f"- [{link.text}]({link.href})")
            else:
                link_lines.append(f"- {link.text}")
        if len(link_lines) > 1:
            parts.append("\n".join(link_lines))

    # Priority 4: Visible page text
    if render_data.text and render_data.text.strip():
        parts.append("# Rendered visible page text\n")
        parts.append(render_data.text.strip()[:45_000])

    # Priority 5: Rendered HTML as plain text
    if render_data.html and render_data.html.strip():
        plain = re.sub(r"<script[\s\S]*?</script>", " ", render_data.html, flags=re.IGNORECASE)
        plain = re.sub(r"<style[\s\S]*?</style>", " ", plain, flags=re.IGNORECASE)
        plain = re.sub(r"<[^>]+>", " ", plain)
        plain = re.sub(r"\s{2,}", " ", plain).strip()
        if len(plain) > 500:
            parts.append("# Rendered page plain text\n")
            parts.append(plain[:30_000])

    combined = "\n\n".join(part for part in parts if part and part.strip())
    combined = "\n".join(combined.splitlines())

    if len(combined) > MAX_EXTRACTION_CHARS:
        combined = combined[:MAX_EXTRACTION_CHARS] + "\n\n[...truncated...]"

    return combined

def preparse_program_blocks(markdown: str) -> str:
    """
    Detect and reformat repeated program card structures in extraction markdown.
    If the markdown already contains clearly structured API-extracted records
    (## Program blocks with Name: fields) leave it untouched.
    Otherwise attempt to identify repeated card patterns and reformat them.
    Returns cleaned markdown ready for model extraction.
    """
    import re as _re

    if not markdown or not markdown.strip():
        return markdown

    # If we already have well-structured program blocks from API capture, do not touch them.
    existing_blocks = len(_re.findall(r"^Name:\s*.+", markdown, _re.MULTILINE))
    if existing_blocks >= 5:
        return markdown

    # Detect degree abbreviations followed by program names as candidate headings.
    # This intentionally stays conservative so we do not rewrite normal prose.
    degree_line_pattern = _re.compile(
        r"^\s*([^\n]{0,120}?\b(?:BSc|BA|BEng|BBA|LLB|BEd|MSc|MA|MBA|MEng|MRes|MPhil|LLM|PhD|DPhil|DBA|"
        r"HND|HNC|PgDip|PgCert|Foundation|Diploma|Certificate)\b[^\n]{0,180})\s*$",
        _re.MULTILINE
    )

    raw_degree_lines = degree_line_pattern.findall(markdown)

    # Clean and deduplicate candidate titles.
    degree_lines: list[str] = []
    seen: set[str] = set()

    reject_fragments = [
        "cookie", "privacy", "terms", "navigation", "menu", "footer", "login",
        "sign in", "newsletter", "follow us", "contact us", "apply now",
    ]

    for line in raw_degree_lines:
        clean_line = " ".join(str(line).split()).strip(" -|•\t")
        if not clean_line:
            continue
        if len(clean_line) < 4 or len(clean_line) > 220:
            continue

        lower = clean_line.lower()
        if any(fragment in lower for fragment in reject_fragments):
            continue

        key = lower
        if key in seen:
            continue

        seen.add(key)
        degree_lines.append(clean_line)

    # Only reformat if we found a reasonable number of degree/title-like lines.
    if len(degree_lines) < 3:
        return markdown

    blocks = ["# Pre-parsed program records", ""]
    blocks.append(f"Found {len(degree_lines)} likely program titles. Extracted below.")
    blocks.append("")

    for i, line in enumerate(degree_lines[:400], start=1):
        blocks.append(f"## Program {i}")
        blocks.append(f"Name: {line}")
        blocks.append("")

    preparsed = "\n".join(blocks).strip()

    # Prepend the preparsed section and keep original markdown for context.
    combined = preparsed + "\n\n# Original rendered content for reference\n\n" + markdown

    if len(combined) > MAX_EXTRACTION_CHARS:
        combined = combined[:MAX_EXTRACTION_CHARS] + "\n\n[...truncated...]"

    return combined

def detect_page_type(markdown: str, url: str = "") -> str:
    """
    Classify the rendered content before preparsing.

    Important rule:
    - Only "listing" pages go through preparse_program_blocks().
    - "detail" and "unknown" pages are left untouched to avoid turning sidebars,
      related courses, and navigation links into fake program records.
    """
    text = (markdown or "").lower()
    url_l = (url or "").lower()

    listing_signals = [
        "find a course", "search courses", "course search", "all courses",
        "our courses", "browse courses", "filter by", "subject area",
        "load more", "view course", "view programme", "view program",
        "undergraduate courses", "postgraduate courses", "search results",
    ]

    detail_signals = [
        "course overview", "programme overview", "program overview",
        "entry requirements", "admission requirements", "tuition fees",
        "international fees", "modules", "what you will study",
        "career opportunities", "apply now", "duration", "intake",
        "start date", "study mode", "campus", "qualification",
        "course content", "fees and funding", "how to apply",
    ]

    detail_url_hints = [
        "/courses/", "/course/", "/programmes/", "/programme/",
        "/programs/", "/program/",
    ]

    listing_url_hints = [
        "course-search", "find-a-course", "courses/search", "programmes/search",
        "programs/search", "/courses?", "/programmes?", "/programs?",
    ]

    listing_score = sum(1 for s in listing_signals if s in text)
    detail_score = sum(1 for s in detail_signals if s in text)

    program_card_count = len(re.findall(r"^##\s+Program card\b", markdown or "", re.MULTILINE | re.IGNORECASE))
    program_record_count = len(re.findall(r"^Name:\s*.+", markdown or "", re.MULTILINE))
    link_count = len(re.findall(r"\[[^\]]+\]\((https?://[^)]+)\)", markdown or ""))

    if any(h in url_l for h in detail_url_hints):
        detail_score += 2
    if any(h in url_l for h in listing_url_hints):
        listing_score += 3

    # Captured API records or many grouped cards strongly indicate a listing.
    if program_record_count >= 5 or program_card_count >= 5:
        return "listing"

    # A detail URL with detail content should stay detail even if it has related links.
    if detail_score >= 3 and any(h in url_l for h in detail_url_hints):
        return "detail"

    if detail_score >= 4 and listing_score < 3:
        return "detail"

    if listing_score >= 3 and link_count >= 5:
        return "listing"

    if detail_score >= 3:
        return "detail"

    return "unknown"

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
    return f"""You are a precise university data extraction tool. Extract every academic program from the content provided and return structured data as a JSON array.

The content may come from a rendered university page, captured network API responses, grouped program cards, or a program listing page.

Return ONLY a valid JSON array. No markdown fences, no explanation, no preamble. Start with [ and end with ].

Each object must have exactly these keys. Use "" for any field not found. Never invent data.

"name" - full official program name
"url" - absolute URL to the program page. Resolve relative paths against {source_url}. Use "" if not found.
"level" - exactly one of: "Bachelor's" / "Master's" / "PhD / Doctorate" / "Foundation" / "Certificate / Diploma" / "Other"
  BSc/BA/BEng/BBA/BComm/LLB = Bachelor's
  MSc/MA/MBA/MEng/MRes/MPhil/LLM/PgDip/PgCert/Postgraduate Diploma/Postgraduate Certificate = Master's
  PhD/DPhil/DBA/EdD/Doctorate = PhD / Doctorate
  Foundation Year/Access Course/Pathway = Foundation
  HND/HNC/Associate Degree/short course/professional certificate = Certificate / Diploma
"department" - department name if stated, otherwise ""
"faculty" - faculty or college name if stated, otherwise ""
"location" - campus city or name if stated. Use "Online" if fully online. Otherwise ""
"mode" - exactly one of: "On-campus" / "Online" / "Blended" / ""
  On-campus: in-person, face-to-face, classroom-based, physical classes, campus-based
  Online: distance learning, distance education, e-learning, fully online, virtual, remote
  Blended: hybrid, mixed-mode, partially online, flexible
"duration" - program length if stated (e.g. "3 years", "18 months"), otherwise ""
"language_of_instruction" - use "English" if confirmed English-medium, otherwise ""
"description" - official program description only. Exclude: social media, marketing, navigation, cookie notices, calls to apply. Use simple HTML: <strong>, <ul><li>, <ol><li>, <p> only. Use "" if not found.
"intake_dates" - start months or semesters if stated (e.g. "September", "January / September"), otherwise ""
"application_deadline" - deadline if stated, otherwise ""
"fee_international" - international/overseas tuition fee amount only, no currency symbol
"fee_domestic" - domestic/local/home student fee amount only, no currency symbol
"fee_eu" - EU student fee if separately stated, otherwise ""
"fee_state" - in-state fee for US public universities, otherwise ""
"fee_out_of_state" - out-of-state fee for US public universities, otherwise ""
"fee_per" - exactly one of: "per year" / "per semester" / "per credit" / "total" / ""
"currency" - ISO code: £=GBP $=USD €=EUR A$=AUD RM=MYR S$=SGD C$=CAD. Use "" if not found.
"financial_aid" - use exactly "FINANCIAL_AID_AVAILABLE" if any financial aid, bursary, or grant is mentioned. Otherwise "".
"scholarship" - "Yes" if scholarships mentioned, "No" if explicitly none, "" if not mentioned
"scholarship_details" - brief description of scholarships if stated, otherwise ""
"accreditation" - professional body accreditation if stated (e.g. "AACSB", "ABET"), otherwise ""
"entry_requirements_general" - general academic entry requirements, otherwise ""
"entry_requirements_international" - international-specific requirements if separately stated, otherwise ""
"entry_alevel" - A-level requirements if stated, otherwise ""
"entry_ib" - IB Diploma score if stated, otherwise ""
"entry_gpa" - minimum GPA if stated, otherwise ""
"entry_sat" - SAT score if stated, otherwise ""
"entry_act" - ACT score if stated, otherwise ""
"entry_ielts" - IELTS score and component requirements if stated, otherwise ""
"entry_toefl" - TOEFL score if stated, otherwise ""
"entry_pte" - PTE Academic score if stated, otherwise ""
"entry_duolingo" - Duolingo English Test score if stated, otherwise ""
"entry_cambridge" - Cambridge English qualification if stated, otherwise ""
"entry_other_english" - other English qualifications if stated, otherwise ""
"entry_gre" - GRE requirement if stated, otherwise ""
"entry_gmat" - GMAT requirement if stated, otherwise ""
"entry_work_experience" - work experience requirement if stated, otherwise ""
"rec_letter" - "Yes" if references/recommendation letters required, "No" if explicitly not required, "" if not mentioned
"personal_statement" - "Yes" / "No" / "" same rules
"portfolio" - "Yes" / "No" / "" same rules
"interview" - "Yes" / "No" / "" same rules
"narrow_subject" - leave as ""
"broad_subject" - leave as ""

Rules:
- Only extract genuine academic programs. Skip news, events, staff, login, FAQs, social media.
- Never invent data. If not explicitly on the page, use "".
- Deduplicate: same name and level = include once.
- For listing pages where most detail fields are missing: extract the name, URL, and level at minimum. Leave other fields blank. Do not reject a program just because details are missing.
- Prioritise captured API program records and grouped program cards when present.
- Return every program found. Do not truncate the list."""


async def call_openrouter(markdown: str, source_url: str, page_type: str = "unknown") -> list[dict]:
    """
    Send extraction markdown to OpenRouter and return a parsed program list.
    Raises ValueError if no programs are found or JSON cannot be parsed.
    Raises httpx.HTTPStatusError on API errors.
    """
    if not OPENROUTER_API_KEY:
        raise ValueError("OPENROUTER_API_KEY environment variable is not set.")

    system_prompt = build_extraction_system_prompt(source_url)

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
                "max_tokens": 8192,
                "temperature": 0.1,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"Detected page type: {page_type}\n\nIf page type is detail, extract only the primary program described by this page. Ignore related programs, sidebars, navigation links, footers, social links, and recommended courses. Return exactly one record unless the page clearly contains multiple full program records.\n\nIf page type is listing, extract all genuine academic programs visible in the listing/cards/API records.\n\nContent:\n\n{markdown}"},
                ],
            },
        )

        if response.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"OpenRouter returned HTTP {response.status_code}: {response.text[:500]}",
                request=response.request,
                response=response,
            )

    data = response.json()
    try:
        raw_text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(f"Unexpected OpenRouter response shape: {str(exc)}")

    clean = raw_text.strip()
    clean = re.sub(r"^```json\s*", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"^```\s*", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"```\s*$", "", clean).strip()

    try:
        parsed = json.loads(clean)
        if isinstance(parsed, list):
            return parsed
    except json.JSONDecodeError:
        pass

    match = re.search(r"\[[\s\S]*\]", clean)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            pass

    raise ValueError(f"Could not parse model response as JSON array. Raw response (first 500 chars): {raw_text[:500]}")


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


async def click_load_more_buttons(page, max_clicks: int = 5, warnings: list = None) -> None:
    if warnings is None:
        warnings = []
    found_any = False
    for _ in range(max_clicks):
        clicked_this_round = False
        for text in LOAD_MORE_TEXTS:
            try:
                locator = page.get_by_role("button", name=text, exact=False)
                if await locator.first.is_visible(timeout=800):
                    found_any = True
                    await locator.first.click(timeout=2000)
                    await asyncio.sleep(POST_CLICK_WAIT_MS / 1000)
                    clicked_this_round = True
                    break
            except Exception:
                pass
            try:
                locator = page.get_by_role("link", name=text, exact=False)
                if await locator.first.is_visible(timeout=800):
                    found_any = True
                    await locator.first.click(timeout=2000)
                    await asyncio.sleep(POST_CLICK_WAIT_MS / 1000)
                    clicked_this_round = True
                    break
            except Exception:
                pass
        if not clicked_this_round:
            break
    # No warning if no load-more button exists. That is normal for many pages.
    # If a button exists and every click fails, the page interaction simply continues.


async def expand_details_and_tabs(page, max_clicks: int = 30, warnings: list = None) -> None:
    if warnings is None:
        warnings = []
    try:
        await page.evaluate("() => { document.querySelectorAll('details').forEach(d => d.open = true); }")
    except Exception:
        warnings.append("Could not expand native details elements.")

    clicked = 0
    for text in DETAIL_REVEAL_TEXTS:
        if clicked >= max_clicks:
            break
        try:
            buttons = page.get_by_role("button", name=text, exact=False)
            count   = await buttons.count()
            for i in range(min(count, 8)):
                if clicked >= max_clicks:
                    break
                btn = buttons.nth(i)
                try:
                    if await btn.is_visible(timeout=500):
                        await btn.click(timeout=1500)
                        clicked += 1
                        await asyncio.sleep(0.25)
                except Exception:
                    pass
        except Exception:
            pass

    try:
        expanded_count = await page.evaluate(
            """
            async () => {
                const buttons = Array.from(document.querySelectorAll(
                    'button[aria-expanded="false"], [role="button"][aria-expanded="false"]'
                ));
                let clicked = 0;
                for (const b of buttons.slice(0, 40)) {
                    const text = (b.innerText || b.textContent || '').toLowerCase();
                    const useful = [
                        'details','overview','entry','fees','tuition','duration',
                        'intake','study','mode','delivery','course','programme',
                        'program','key information'
                    ].some(k => text.includes(k));
                    if (!useful && text.length > 40) continue;
                    try { b.click(); clicked++; await new Promise(r => setTimeout(r, 150)); } catch(e) {}
                }
                return clicked;
            }
            """
        )
        if expanded_count:
            clicked += int(expanded_count)
    except Exception:
        pass

    if clicked:
        await asyncio.sleep(1)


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
# Endpoint
# ---------------------------------------------------------------------------

@app.get("/")
async def health():
    return {"status": "ok", "service": "uniscrape-render-api"}


@app.post("/render", response_model=RenderResponse)
async def render(request: RenderRequest):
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
        # Step 4: Auto-scroll (triggers lazy-load and more network requests)
        # ----------------------------------------------------------------
        await auto_scroll(page, max_scrolls=10, delay_ms=POST_SCROLL_WAIT_MS)

        # ----------------------------------------------------------------
        # Step 5: Click load-more buttons (triggers more network requests)
        # ----------------------------------------------------------------
        await click_load_more_buttons(page, max_clicks=5, warnings=warnings)

        # ----------------------------------------------------------------
        # Step 6: Expand accordions / tabs / details
        # ----------------------------------------------------------------
        await expand_details_and_tabs(page, max_clicks=30, warnings=warnings)

        # ----------------------------------------------------------------
        # Step 7: Second scroll after expansions
        # ----------------------------------------------------------------
        await auto_scroll(page, max_scrolls=5, delay_ms=POST_SCROLL_WAIT_MS)

        # ----------------------------------------------------------------
        # Step 8: Final wait
        # ----------------------------------------------------------------
        await asyncio.sleep(POST_LOAD_WAIT_MS / 1000)

        # ----------------------------------------------------------------
        # Step 9: Collect main page HTML and text
        # ----------------------------------------------------------------
        main_html = await page.content()
        all_html_parts.append(main_html)

        main_text = ""
        try:
            main_text = await page.locator("body").inner_text(timeout=5000)
        except Exception:
            warnings.append("No visible body text extracted from main page.")
        all_text_parts.append(main_text)

        # ----------------------------------------------------------------
        # Step 10: Pagination - follow numbered pages
        # ----------------------------------------------------------------
        pages_followed = await follow_pagination(page, url_str, warnings)

        if pages_followed > 0:
            # Collect HTML/text from the last paginated page
            try:
                paginated_html = await page.content()
                all_html_parts.append(paginated_html)
            except Exception:
                pass
            try:
                paginated_text = await page.locator("body").inner_text(timeout=5000)
                all_text_parts.append(paginated_text)
            except Exception:
                pass

        # ----------------------------------------------------------------
        # Step 11: Process captured network responses
        # ----------------------------------------------------------------
        captured_apis: list[CapturedApiResponse] = []

        for cap in captured_responses_raw:
            body         = cap["body"]
            resp_url     = cap["url"]
            content_type = cap["contentType"]

            score, has_strong_signal = score_captured_body(resp_url, body)

            if score < 10:
                continue

            # Try to parse as JSON and extract program records
            programs: list[CapturedProgram] = []
            try:
                parsed = json.loads(body)
                programs = extract_programs_from_json(parsed, source_url=url_str)
            except json.JSONDecodeError:
                pass  # Not valid JSON - still keep for body preview

            captured_apis.append(CapturedApiResponse(
                endpointUrl=resp_url,
                contentType=content_type,
                score=score,
                bodyPreview=body[:500],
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
        html = main_html  # primary HTML is the main page
        text = "\n\n---\n\n".join(p for p in all_text_parts if p.strip())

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


@app.post("/extract", response_model=ExtractResponse)
async def extract(request: ExtractRequest):
    """
    Full acquisition + extraction pipeline.

    Secured with SHARED_PASSWORD.
    Uses the existing /render logic to acquire page data, then builds extraction
    markdown and calls OpenRouter unless debug=True.
    """
    url_str = str(request.url)

    if not SHARED_PASSWORD:
        raise HTTPException(status_code=503, detail="Server not configured: SHARED_PASSWORD not set.")

    if request.password != SHARED_PASSWORD:
        raise HTTPException(status_code=401, detail="Invalid password.")

    if not OPENROUTER_API_KEY and not request.debug:
        raise HTTPException(status_code=503, detail="Server not configured: OPENROUTER_API_KEY not set.")

    # Reuse /render as the single source of truth for acquisition.
    render_data = await render(RenderRequest(url=request.url))

    markdown = build_extraction_markdown(render_data, url_str)
    markdown_before_preparser = markdown
    page_type = detect_page_type(markdown_before_preparser, url_str)

    if page_type == "listing":
        markdown = preparse_program_blocks(markdown_before_preparser)
        preparser_ran = True
    else:
        # Detail/unknown pages must stay untouched. This prevents sidebars,
        # related courses, navigation, and social links from becoming fake records.
        markdown = markdown_before_preparser
        preparser_ran = False

    markdown_chars_before = len(markdown_before_preparser or "")
    markdown_chars_after = len(markdown or "")

    warnings = list(render_data.warnings or [])
    warnings.append(f"Detected page type: {page_type}; preparser ran: {'yes' if preparser_ran else 'no'}.")

    if render_data_is_security_challenge(render_data, markdown):
        warning = "Rendered page appears to be a Cloudflare/security verification page, not university content."
        warnings.append(warning)

        if request.debug:
            return ExtractResponse(
                programs=[],
                programCount=0,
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
            )

        raise HTTPException(
            status_code=422,
            detail=warning + " Run /extract with debug=true to inspect the markdown.",
        )

    if request.debug:
        return ExtractResponse(
            programs=[],
            programCount=0,
            markdown=markdown,
            renderStats=render_data.stats,
            warnings=warnings,
            modelUsed=OPENROUTER_MODEL,
            source="debug - no model call",
            debug=True,
            pageType=page_type,
            preparserRan=preparser_ran,
            markdownCharsBeforePreparser=markdown_chars_before,
            markdownCharsAfterPreparser=markdown_chars_after,
        )

    try:
        raw_programs = await call_openrouter(markdown, url_str, page_type=page_type)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except httpx.HTTPStatusError as exc:
        raise HTTPException(status_code=502, detail=f"OpenRouter request failed: {str(exc)}")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Model extraction failed: {str(exc)}")

    validated: list[ExtractedProgram] = []
    seen: set[tuple[str, str]] = set()

    for item in raw_programs:
        if not isinstance(item, dict):
            continue

        name = str(item.get("name", "") or "").strip()
        if not name:
            continue

        cleaned = {
            key: str(value) if value is not None else ""
            for key, value in item.items()
            if key in ExtractedProgram.model_fields
        }
        cleaned.setdefault("name", name)

        try:
            program = ExtractedProgram(**cleaned)
        except Exception:
            continue

        dedupe_key = (program.name.lower().strip(), program.level.lower().strip())
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        validated.append(program)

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
        programs=validated,
        programCount=len(validated),
        markdown=markdown,
        renderStats=render_data.stats,
        warnings=warnings,
        modelUsed=OPENROUTER_MODEL,
        source="playwright + openrouter",
        debug=False,
        pageType=page_type,
        preparserRan=preparser_ran,
        markdownCharsBeforePreparser=markdown_chars_before,
        markdownCharsAfterPreparser=markdown_chars_after,
    )
