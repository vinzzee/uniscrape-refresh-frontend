"""
UniScrape Backend - main.py
Renders JavaScript-heavy university pages using Playwright and returns
the fully rendered HTML to the UniScrape frontend.

Single endpoint: POST /render
"""

import asyncio
from contextlib import asynccontextmanager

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

# Allow all localhost ports for local development
ALLOWED_ORIGIN_REGEX = r"http://localhost(:\d+)?"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

NAVIGATION_TIMEOUT_MS = 30_000   # 30 seconds total per request
NETWORK_IDLE_TIMEOUT_MS = 15_000  # wait up to 15s for networkidle
POST_LOAD_WAIT_MS = 2_000        # extra 2s after networkidle for lazy content


# ---------------------------------------------------------------------------
# Playwright browser lifecycle
# ---------------------------------------------------------------------------

# We keep one shared browser instance alive for the lifetime of the server.
# This is much faster than launching a new browser per request.

_playwright = None
_browser = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start Playwright + Chromium on startup, shut down cleanly on exit."""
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
    # Cleanup
    await _browser.close()
    await _playwright.stop()
    print("Playwright browser stopped.")


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(
    title="UniScrape Render API",
    description="Renders university pages with Playwright and returns HTML.",
    version="1.0.0",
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


class RenderResponse(BaseModel):
    url: str
    html: str
    source: str = "playwright"


class ErrorResponse(BaseModel):
    error: str
    url: str


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/")
async def health():
    """Health check - confirms the server is running."""
    return {"status": "ok", "service": "uniscrape-render-api"}


@app.post("/render", response_model=RenderResponse)
async def render(request: RenderRequest):
    """
    Render a university page using Playwright and return the full HTML.

    The frontend calls this when a static HTML fetch does not contain
    the program listing (i.e. the page is JavaScript-rendered).
    """
    url_str = str(request.url)

    if _browser is None:
        raise HTTPException(status_code=503, detail="Browser not ready. Try again in a moment.")

    context = None
    try:
        # Each request gets its own browser context (isolated cookies/cache)
        context = await _browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1280, "height": 900},
            java_script_enabled=True,
        )
        page = await context.new_page()

        # Block image, font, and media requests to speed up loading
        await page.route(
            "**/*.{png,jpg,jpeg,gif,webp,svg,woff,woff2,ttf,otf,mp4,mp3,pdf}",
            lambda route: route.abort()
        )

        # Navigate to the URL
        await page.goto(url_str, timeout=NAVIGATION_TIMEOUT_MS, wait_until="domcontentloaded")

        # Wait for network to go idle so JS-rendered content loads
        try:
            await page.wait_for_load_state("networkidle", timeout=NETWORK_IDLE_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            # networkidle timed out - page may still have content, continue anyway
            pass

        # Extra wait for lazy-loaded content (tabs, accordions, etc.)
        await asyncio.sleep(POST_LOAD_WAIT_MS / 1000)

        # Get the fully rendered HTML
        html = await page.content()

        return RenderResponse(url=url_str, html=html, source="playwright")

    except PlaywrightTimeoutError:
        raise HTTPException(
            status_code=504,
            detail=f"Page load timed out after {NAVIGATION_TIMEOUT_MS // 1000} seconds: {url_str}"
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Render failed: {str(e)}")
    finally:
        if context:
            await context.close()
