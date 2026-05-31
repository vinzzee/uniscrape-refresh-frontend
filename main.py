"""
UniScrape Backend - main.py v2.2
Renders JavaScript-heavy university pages using Playwright.
Returns rendered HTML, visible text, extracted links, program links,
stricter program cards, page stats, and warnings.

Endpoint: POST /render
"""

import asyncio
import time
from contextlib import asynccontextmanager
from typing import List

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

NAVIGATION_TIMEOUT_MS = 30_000
NETWORK_IDLE_TIMEOUT_MS = 15_000
POST_LOAD_WAIT_MS = 2_000
POST_SCROLL_WAIT_MS = 800
POST_CLICK_WAIT_MS = 1_500

MAX_LINKS = 1000
MAX_PROGRAM_LINKS = 300
MAX_PROGRAM_CARDS = 300

# Keywords that suggest a link/card leads to a program or course page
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

# Cookie/consent button texts to try clicking
COOKIE_BUTTON_TEXTS = [
    "accept all", "accept cookies", "accept", "agree", "i agree",
    "allow all", "allow cookies", "ok", "okay", "got it",
    "continue", "close", "dismiss", "i understand",
]

# Load-more button texts to try clicking
LOAD_MORE_TEXTS = [
    "load more", "show more", "view more", "more results", "see more",
    "load courses", "show courses", "view all", "load all", "show all results",
    "more programmes", "more programs",
]

# Buttons/tabs/accordions that may reveal details inside program cards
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
_browser = None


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
    description="Renders university pages with Playwright and returns structured extraction data.",
    version="2.2.0",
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
    text: str = ""
    href: str = ""
    title: str = ""


class ProgramCard(BaseModel):
    title: str = ""
    url: str = ""
    text: str = ""
    source: str = ""


class RenderStats(BaseModel):
    htmlLength: int
    textLength: int
    linkCount: int
    programLinkCount: int
    programCardCount: int
    renderTimeMs: int


class RenderResponse(BaseModel):
    url: str
    html: str
    text: str = ""
    links: List[RenderLink] = Field(default_factory=list)
    programLinks: List[RenderLink] = Field(default_factory=list)
    programCards: List[ProgramCard] = Field(default_factory=list)
    stats: RenderStats
    warnings: List[str] = Field(default_factory=list)
    source: str = "playwright"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def dismiss_cookie_banners(page) -> None:
    """
    Try to click common cookie consent / GDPR banner buttons.
    Silently ignores failures - never crashes the render.
    """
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
    """
    Scroll down gradually to trigger lazy-loaded content.
    Stops early if the page height stops growing.
    """
    previous_height = 0
    stable_rounds = 0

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
    """
    Try to click 'Load more' style buttons to reveal additional program listings.
    """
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
    """
    Try to reveal hidden detail sections, tabs, accordions, and <details> blocks
    without intentionally navigating away from the page.
    """
    if warnings is None:
        warnings = []

    try:
        await page.evaluate(
            """
            () => {
                document.querySelectorAll('details').forEach(d => d.open = true);
            }
            """
        )
    except Exception:
        warnings.append("Could not expand native details elements.")

    clicked = 0

    for text in DETAIL_REVEAL_TEXTS:
        if clicked >= max_clicks:
            break

        try:
            buttons = page.get_by_role("button", name=text, exact=False)
            count = await buttons.count()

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
                        'details', 'overview', 'entry', 'fees', 'tuition', 'duration',
                        'intake', 'study', 'mode', 'delivery', 'course', 'programme',
                        'program', 'key information'
                    ].some(k => text.includes(k));

                    if (!useful && text.length > 40) continue;

                    try {
                        b.click();
                        clicked++;
                        await new Promise(r => setTimeout(r, 150));
                    } catch (e) {}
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


def has_any_keyword(text: str, keywords: set[str]) -> bool:
    lower = (text or "").lower()
    return any(kw in lower for kw in keywords)


def is_likely_program_link(link: dict) -> bool:
    """
    Returns True if a link's text or href suggests it leads to a program/course page.
    """
    text = (link.get("text") or "").lower()
    href = (link.get("href") or "").lower()
    combined = text + " " + href
    return any(kw in combined for kw in PROGRAM_KEYWORDS)


def clean_card_text(text: str) -> str:
    """
    Normalize noisy card text while preserving useful line breaks.
    """
    if not text:
        return ""

    lines = []
    seen = set()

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
    """
    Checks whether the detected title looks like an actual academic program title.
    """
    if not title:
        return False

    lower = title.lower()

    if len(title.strip()) < 3:
        return False

    if len(title.strip()) > 180:
        return False

    if has_any_keyword(lower, GENERIC_REJECT_KEYWORDS):
        return False

    return has_any_keyword(lower, STRONG_PROGRAM_TITLE_KEYWORDS) or has_any_keyword(lower, PROGRAM_KEYWORDS)


def should_keep_program_card(title: str, url: str, card_text: str) -> bool:
    """
    Strict filter for grouped program cards.

    Keeps only blocks that have a title or URL and look like real program cards.
    Rejects generic content blocks such as portfolio advice, admissions text,
    cookie blocks, navigation containers, etc.
    """
    title = (title or "").strip()
    url = (url or "").strip()
    card_text = (card_text or "").strip()

    if not card_text:
        return False

    # Important: reject blocks like the LCCA portfolio/admissions content
    # that have no detected program title and no program URL.
    if not title and not url:
        return False

    blob = f"{title} {url} {card_text}".lower()

    if has_any_keyword(blob, GENERIC_REJECT_KEYWORDS):
        # Allow only if there is still a strong title or program URL.
        if not is_strong_program_title(title) and not is_likely_program_link({"text": title, "href": url}):
            return False

    has_program_signal = has_any_keyword(blob, PROGRAM_KEYWORDS)
    has_detail_signal = has_any_keyword(blob, PROGRAM_CARD_KEYWORDS)
    has_strong_title = is_strong_program_title(title)
    has_program_url = is_likely_program_link({"text": title, "href": url})

    if not has_program_signal and not has_program_url and not has_strong_title:
        return False

    # Prefer cards with actual attached metadata/details.
    # But allow title/url-only cards only when the title or URL is clearly program-like.
    if not has_detail_signal and len(card_text) < 120:
        return has_strong_title or has_program_url

    return True


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/")
async def health():
    """Health check."""
    return {"status": "ok", "service": "uniscrape-render-api"}


@app.post("/render", response_model=RenderResponse)
async def render(request: RenderRequest):
    """
    Render a university page with Playwright and return structured extraction data.

    Returns:
    - html: fully rendered HTML
    - text: visible page text
    - links: all links on the page
    - programLinks: links likely pointing to program/course pages
    - programCards: stricter grouped visible program/card blocks with nearby details
    - stats: page size and render timing
    - warnings: issues encountered during rendering
    """
    url_str = str(request.url)
    warnings = []
    start_ms = time.time() * 1000

    if _browser is None:
        raise HTTPException(status_code=503, detail="Browser not ready. Try again in a moment.")

    context = None

    try:
        context = await _browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1280, "height": 900},
            java_script_enabled=True,
        )
        page = await context.new_page()

        # Block images, fonts, and media to speed up loading.
        # Do NOT block scripts/XHR/fetch because university listings often load through JS.
        await page.route(
            "**/*.{png,jpg,jpeg,gif,webp,svg,woff,woff2,ttf,otf,mp4,mp3,pdf}",
            lambda route: route.abort()
        )

        # --- Step 1: Navigate ---
        await page.goto(url_str, timeout=NAVIGATION_TIMEOUT_MS, wait_until="domcontentloaded")

        # --- Step 2: Wait for network idle ---
        try:
            await page.wait_for_load_state("networkidle", timeout=NETWORK_IDLE_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            warnings.append("networkidle timed out; continued with available content.")

        # --- Step 3: Dismiss cookie banners ---
        await dismiss_cookie_banners(page)

        # --- Step 4: Auto-scroll to trigger lazy-loaded content ---
        await auto_scroll(page, max_scrolls=10, delay_ms=POST_SCROLL_WAIT_MS)

        # --- Step 5: Click load-more buttons ---
        await click_load_more_buttons(page, max_clicks=5, warnings=warnings)

        # --- Step 6: Expand visible accordions/tabs/details ---
        await expand_details_and_tabs(page, max_clicks=30, warnings=warnings)

        # --- Step 7: One more scroll after expansions ---
        await auto_scroll(page, max_scrolls=5, delay_ms=POST_SCROLL_WAIT_MS)

        # --- Step 8: Final wait ---
        await asyncio.sleep(POST_LOAD_WAIT_MS / 1000)

        # --- Step 9: Extract HTML ---
        html = await page.content()

        # --- Step 10: Extract visible text ---
        text = ""
        try:
            text = await page.locator("body").inner_text(timeout=5000)
        except Exception:
            warnings.append("No visible body text extracted.")

        # --- Step 11: Extract all links ---
        raw_links = []
        try:
            raw_links = await page.eval_on_selector_all(
                "a",
                """els => els.map(a => ({
                    text:  (a.innerText || a.textContent || '').trim().slice(0, 200),
                    href:  a.href  || '',
                    title: a.title || ''
                })).filter(x => x.text || x.href)"""
            )
        except Exception:
            warnings.append("Could not extract page links.")

        # Deduplicate by href and cap
        seen_hrefs = set()
        links = []

        for lnk in raw_links:
            href = lnk.get("href", "")

            if href and href in seen_hrefs:
                continue

            if href:
                seen_hrefs.add(href)

            links.append(RenderLink(**lnk))

            if len(links) >= MAX_LINKS:
                break

        # --- Step 12: Filter program links ---
        program_links = [
            lnk for lnk in links
            if is_likely_program_link({"text": lnk.text, "href": lnk.href})
        ][:MAX_PROGRAM_LINKS]

        # --- Step 13: Extract stricter likely program cards ---
        raw_cards = []

        try:
            raw_cards = await page.evaluate(
                """
                () => {
                    const programKeywords = [
                        'course', 'courses', 'programme', 'programmes', 'program', 'programs',
                        'undergraduate', 'postgraduate', 'bachelor', 'master', 'masters',
                        'msc', 'ma', 'mba', 'bsc', 'ba', 'beng', 'phd', 'doctorate',
                        'diploma', 'certificate', 'degree', 'study'
                    ];

                    const detailKeywords = [
                        'duration', 'intake', 'start date', 'study mode', 'mode',
                        'delivery', 'delivered', 'campus', 'location', 'fees', 'fee',
                        'tuition', 'entry', 'requirements', 'qualification', 'award',
                        'level', 'full-time', 'part-time', 'online', 'blended', 'on campus',
                        'on-campus'
                    ];

                    const badKeywords = [
                        'cookie', 'privacy', 'newsletter', 'follow us', 'social',
                        'login', 'sign in', 'menu', 'navigation', 'portfolio advice',
                        'what is a portfolio', 'why is a portfolio important'
                    ];

                    const selectors = [
                        'article',
                        'li',
                        '[class*="course"]',
                        '[class*="program"]',
                        '[class*="programme"]',
                        '[class*="card"]',
                        '[class*="result"]',
                        '[class*="listing"]',
                        '[data-testid*="course"]',
                        '[data-testid*="program"]',
                        '[data-testid*="programme"]'
                    ];

                    function norm(s) {
                        return (s || '').replace(/\\s+/g, ' ').trim();
                    }

                    function lineText(el) {
                        return (el.innerText || el.textContent || '').trim();
                    }

                    function hasAny(text, keywords) {
                        const t = text.toLowerCase();
                        return keywords.some(k => t.includes(k));
                    }

                    function scoreElement(el) {
                        const text = lineText(el);
                        const lower = text.toLowerCase();

                        if (!text || text.length < 30 || text.length > 2200) return -999;
                        if (hasAny(lower, badKeywords) && !hasAny(lower, programKeywords)) return -200;

                        const links = Array.from(el.querySelectorAll('a[href]'));
                        const headings = Array.from(el.querySelectorAll('h1,h2,h3,h4,h5,h6'));
                        const detailHits = detailKeywords.filter(k => lower.includes(k)).length;
                        const programHits = programKeywords.filter(k => lower.includes(k)).length;

                        let score = 0;
                        score += Math.min(text.length / 60, 25);
                        score += links.length * 10;
                        score += headings.length * 10;
                        score += programHits * 15;
                        score += detailHits * 20;

                        const classBlob = ((el.id || '') + ' ' + (el.className || '')).toLowerCase();

                        if (/course|program|programme|card|result|listing/.test(classBlob)) score += 30;
                        if (/footer|header|nav|menu|cookie|modal|banner|portfolio/.test(classBlob)) score -= 45;

                        // Strong preference for elements that actually contain links/headings.
                        if (!links.length && !headings.length) score -= 30;

                        return score;
                    }

                    const nodeSet = new Set();

                    selectors.forEach(sel => {
                        document.querySelectorAll(sel).forEach(el => nodeSet.add(el));
                    });

                    const candidates = Array.from(nodeSet)
                        .map(el => {
                            const text = lineText(el);

                            const links = Array.from(el.querySelectorAll('a[href]')).map(a => ({
                                text: norm(a.innerText || a.textContent || ''),
                                href: a.href || '',
                                title: a.title || ''
                            })).filter(x => x.text || x.href);

                            const headings = Array.from(el.querySelectorAll('h1,h2,h3,h4,h5,h6'))
                                .map(h => norm(h.innerText || h.textContent || ''))
                                .filter(Boolean);

                            let title = headings[0] || '';

                            if (!title && links.length) {
                                title = links[0].text || links[0].title || '';
                            }

                            const url = links.length ? links[0].href : '';

                            return {
                                title: norm(title).slice(0, 250),
                                url,
                                text,
                                score: scoreElement(el),
                                source: ((el.tagName || '').toLowerCase() + (el.className ? '.' + String(el.className).replace(/\\s+/g, '.') : '')).slice(0, 200)
                            };
                        })
                        .filter(c => c.score > 45)
                        .sort((a, b) => b.score - a.score);

                    const unique = [];
                    const seen = new Set();

                    for (const c of candidates) {
                        const titleKey = (c.title || '').toLowerCase();
                        const textKey = (c.text || '').toLowerCase().slice(0, 250);
                        const urlKey = (c.url || '').toLowerCase();
                        const key = urlKey || titleKey || textKey;

                        if (!key || seen.has(key)) continue;

                        // Reject cards with neither a title nor URL before sending to Python.
                        if (!c.title && !c.url) continue;

                        const isDuplicateParent = unique.some(u => {
                            const small = (u.text || '').toLowerCase();
                            const big = (c.text || '').toLowerCase();

                            return (
                                small.length > 80 &&
                                big.length > small.length * 1.8 &&
                                big.includes(small)
                            );
                        });

                        if (isDuplicateParent) continue;

                        seen.add(key);
                        unique.push(c);

                        if (unique.length >= 300) break;
                    }

                    return unique.map(c => ({
                        title: c.title,
                        url: c.url,
                        text: c.text,
                        source: c.source
                    }));
                }
                """
            )
        except Exception:
            warnings.append("Could not extract grouped program cards.")

        program_cards = []
        seen_card_keys = set()

        for card in raw_cards:
            title = (card.get("title") or "").strip()
            url = (card.get("url") or "").strip()
            card_text = clean_card_text(card.get("text") or "")
            source = (card.get("source") or "").strip()

            if not should_keep_program_card(title, url, card_text):
                continue

            key = (url or title or card_text[:120]).lower()

            if key in seen_card_keys:
                continue

            seen_card_keys.add(key)

            program_cards.append(
                ProgramCard(
                    title=title,
                    url=url,
                    text=card_text,
                    source=source,
                )
            )

            if len(program_cards) >= MAX_PROGRAM_CARDS:
                break

        # --- Step 14: Build warnings for missing data ---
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

        # --- Step 15: Stats ---
        render_time_ms = int(time.time() * 1000 - start_ms)

        stats = RenderStats(
            htmlLength=len(html),
            textLength=len(text),
            linkCount=len(links),
            programLinkCount=len(program_links),
            programCardCount=len(program_cards),
            renderTimeMs=render_time_ms,
        )

        return RenderResponse(
            url=url_str,
            html=html,
            text=text,
            links=links,
            programLinks=program_links,
            programCards=program_cards,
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