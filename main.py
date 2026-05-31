"""
UniScrape Backend - main.py v2.0
Renders JavaScript-heavy university pages using Playwright.
Returns rendered HTML, visible text, extracted links, program links,
page stats, and warnings.

Endpoint: POST /render
"""

import asyncio
import time
from contextlib import asynccontextmanager
from typing import List

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, HttpUrl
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

NAVIGATION_TIMEOUT_MS  = 30_000
NETWORK_IDLE_TIMEOUT_MS = 15_000
POST_LOAD_WAIT_MS       = 2_000
POST_SCROLL_WAIT_MS     = 800
POST_CLICK_WAIT_MS      = 1_500

MAX_LINKS         = 1000
MAX_PROGRAM_LINKS = 300

# Keywords that suggest a link leads to a program or course page
PROGRAM_KEYWORDS = {
    "course", "courses", "programme", "programmes", "program", "programs",
    "undergraduate", "postgraduate", "bachelor", "bachelors", "masters",
    "master", "msc", "ma ", " ma-", "/ma-", "mba", "bsc", "ba ", " ba-",
    "/ba-", "beng", "phd", "doctorate", "doctoral", "diploma", "certificate",
    "degree", "degrees", "study", "faculty", "school-of", "department",
    "postgrad", "undergrad",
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
    description="Renders university pages with Playwright and returns structured extraction data.",
    version="2.0.0",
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


class RenderStats(BaseModel):
    htmlLength: int
    textLength: int
    linkCount: int
    programLinkCount: int
    renderTimeMs: int


class RenderResponse(BaseModel):
    url: str
    html: str
    text: str = ""
    links: List[RenderLink] = []
    programLinks: List[RenderLink] = []
    stats: RenderStats
    warnings: List[str] = []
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
            # Look for visible buttons or links whose text matches
            locator = page.get_by_role("button", name=text, exact=False)
            if await locator.first.is_visible(timeout=1000):
                await locator.first.click(timeout=2000)
                await asyncio.sleep(0.5)
                return  # One successful dismiss is enough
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


async def auto_scroll(page, max_scrolls: int = 8, delay_ms: int = 500) -> None:
    """
    Scroll down gradually to trigger lazy-loaded content.
    Stops early if the page height stops growing.
    """
    previous_height = 0
    for _ in range(max_scrolls):
        try:
            current_height = await page.evaluate("document.body.scrollHeight")
            if current_height == previous_height:
                break  # Page stopped growing - no more lazy content
            previous_height = current_height
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await asyncio.sleep(delay_ms / 1000)
        except Exception:
            break


async def click_load_more_buttons(page, max_clicks: int = 5, warnings: list = None) -> None:
    """
    Try to click 'Load more' style buttons to reveal additional program listings.
    """
    if warnings is None:
        warnings = []

    clicked = 0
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
                    clicked += 1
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
                    clicked += 1
                    clicked_this_round = True
                    break
            except Exception:
                pass

        if not clicked_this_round:
            break  # No more load-more buttons visible

    if not found_any:
        warnings.append("Load-more interaction failed or not found.")


def is_likely_program_link(link: dict) -> bool:
    """
    Returns True if a link's text or href suggests it leads to a program/course page.
    """
    text = (link.get("text") or "").lower()
    href = (link.get("href") or "").lower()
    combined = text + " " + href
    return any(kw in combined for kw in PROGRAM_KEYWORDS)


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
    - stats: page size and render timing
    - warnings: issues encountered during rendering
    """
    url_str  = str(request.url)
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

        # Block images, fonts, and media to speed up loading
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
        await auto_scroll(page, max_scrolls=8, delay_ms=POST_SCROLL_WAIT_MS)

        # --- Step 5: Click load-more buttons ---
        await click_load_more_buttons(page, max_clicks=5, warnings=warnings)

        # --- Step 6: Final wait ---
        await asyncio.sleep(POST_LOAD_WAIT_MS / 1000)

        # --- Step 7: Extract HTML ---
        html = await page.content()

        # --- Step 8: Extract visible text ---
        text = ""
        try:
            text = await page.locator("body").inner_text(timeout=5000)
        except Exception:
            warnings.append("No visible body text extracted.")

        # --- Step 9: Extract all links ---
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
            pass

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

        # --- Step 10: Filter program links ---
        program_links = [
            lnk for lnk in links
            if is_likely_program_link({"text": lnk.text, "href": lnk.href})
        ][:MAX_PROGRAM_LINKS]

        # --- Step 11: Build warnings for missing data ---
        if not text.strip():
            warnings.append("No visible body text extracted.")
        if len(links) < 5:
            warnings.append("Very few links found after rendering.")
        if not program_links:
            warnings.append("No likely program links found.")
        if len(html) < 2000:
            warnings.append("Rendered HTML is short; page may not have fully loaded.")

        # --- Step 12: Stats ---
        render_time_ms = int(time.time() * 1000 - start_ms)
        stats = RenderStats(
            htmlLength=len(html),
            textLength=len(text),
            linkCount=len(links),
            programLinkCount=len(program_links),
            renderTimeMs=render_time_ms,
        )

        return RenderResponse(
            url=url_str,
            html=html,
            text=text,
            links=links,
            programLinks=program_links,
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
