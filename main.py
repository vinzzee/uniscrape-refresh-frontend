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
import re
import time
from contextlib import asynccontextmanager
from typing import List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, HttpUrl
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError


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
    title="UniScrape Render API",
    description="Renders university pages with Playwright, captures network data, returns structured extraction data.",
    version="3.0.0",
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
    if not found_any:
        warnings.append("Load-more interaction failed or not found.")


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


def is_likely_program_link(link: dict) -> bool:
    text     = (link.get("text") or "").lower()
    href     = (link.get("href") or "").lower()
    combined = text + " " + href
    return any(kw in combined for kw in PROGRAM_KEYWORDS)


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
