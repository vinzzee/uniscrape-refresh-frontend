import os


# ---------------------------------------------------------------------------
# Server-side extraction / model configuration
# ---------------------------------------------------------------------------

SHARED_PASSWORD      = os.environ.get("SHARED_PASSWORD", "")
GOOGLE_CLIENT_ID     = os.environ.get("GOOGLE_CLIENT_ID", "")
ADMIN_EMAILS         = set(
    e.strip().lower() for e in os.environ.get(
        "ADMIN_EMAILS",
        "itsvineth05@gmail.com,vineth@ceylonknowledge.com,vinethsam@gmail.com"
    ).split(",") if e.strip()
)
SESSION_SECRET       = os.environ.get("SESSION_SECRET", "")
SESSION_DAYS         = 7
DISABLE_DOCS_IN_PRODUCTION = (
    os.environ.get("DISABLE_DOCS_IN_PRODUCTION", "")
    .strip()
    .lower()
    in {"1", "true", "yes", "on"}
)
OPENROUTER_API_KEY   = os.environ.get("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL     = os.environ.get("OPENROUTER_MODEL") or "deepseek/deepseek-chat-v3-0324:free"
OPENROUTER_URL       = "https://openrouter.ai/api/v1/chat/completions"
MAX_EXTRACTION_CHARS = 80_000
MAX_EXTRACTION_MARKDOWN_CHARS = int(os.getenv("MAX_EXTRACTION_MARKDOWN_CHARS", str(MAX_EXTRACTION_CHARS)))
NORMALIZE_PROGRAM_TITLE_AWARD_ORDER = (
    os.getenv("NORMALIZE_PROGRAM_TITLE_AWARD_ORDER", "1")
    .strip()
    .lower()
    not in {"0", "false", "no", "off"}
)
ENABLE_DETAIL_ENRICHMENT = (
    os.getenv("ENABLE_DETAIL_ENRICHMENT", "0")
    .strip()
    .lower()
    in {"1", "true", "yes", "on"}
)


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
# Captured listing/search JSON must remain large enough for full candidate
# discovery. Parsed JSON is retained independently; this bound only protects
# the raw debug/body copy from unbounded responses.
MAX_RESPONSE_BODY_CHARS = int(
    os.getenv("MAX_RESPONSE_BODY_CHARS", "2000000")
)
MAX_PAGINATION_PAGES    = 5    # max extra pages to follow during pagination


# ---- UCAS deterministic connector config ----

# UCAS is intentionally handled by a source-specific static HTTP connector.
# These limits do not affect generic UniScrape rendering, discovery, or depth-1.
UCAS_MAX_PAGES = int(os.getenv("UCAS_MAX_PAGES", "5"))
UCAS_MAX_COURSES = int(os.getenv("UCAS_MAX_COURSES", "100"))
UCAS_REQUEST_TIMEOUT = float(
    os.getenv(
        "UCAS_REQUEST_TIMEOUT",
        os.getenv("UCAS_HTTP_TIMEOUT_SECONDS", "20"),
    )
)
UCAS_HTTP_TIMEOUT_SECONDS = UCAS_REQUEST_TIMEOUT
UCAS_MAX_RETRIES = int(
    os.getenv(
        "UCAS_MAX_RETRIES",
        os.getenv("UCAS_HTTP_RETRIES", "1"),
    )
)
UCAS_HTTP_RETRIES = UCAS_MAX_RETRIES
UCAS_MAX_CONSECUTIVE_FAILURES = int(
    os.getenv("UCAS_MAX_CONSECUTIVE_FAILURES", "2")
)
UCAS_BASE_DELAY_MS = int(os.getenv("UCAS_BASE_DELAY_MS", "400"))
UCAS_LISTING_DELAY_MS = int(os.getenv("UCAS_LISTING_DELAY_MS", "750"))
UCAS_DETAIL_DELAY_MS = int(os.getenv("UCAS_DETAIL_DELAY_MS", "1500"))
UCAS_BACKOFF_BASE_MS = int(os.getenv("UCAS_BACKOFF_BASE_MS", "3000"))
UCAS_BACKOFF_MAX_MS = int(os.getenv("UCAS_BACKOFF_MAX_MS", "20000"))
UCAS_JITTER_MS = int(os.getenv("UCAS_JITTER_MS", "350"))
UCAS_MAX_CONSECUTIVE_429 = int(os.getenv("UCAS_MAX_CONSECUTIVE_429", "1"))
UCAS_DETAIL_CONCURRENCY = int(
    os.getenv("UCAS_DETAIL_CONCURRENCY", "1")
)
UCAS_CONTINUE_FEES_AFTER_LISTING_RATE_LIMIT = (
    os.getenv("UCAS_CONTINUE_FEES_AFTER_LISTING_RATE_LIMIT", "false")
    .strip()
    .lower()
    in {"1", "true", "yes", "on"}
)
UCAS_LISTING_DELAY_MIN_SECONDS = float(
    os.getenv("UCAS_LISTING_DELAY_MIN_SECONDS", "2")
)
UCAS_LISTING_DELAY_START_SECONDS = float(
    os.getenv("UCAS_LISTING_DELAY_START_SECONDS", "3")
)
UCAS_LISTING_DELAY_MAX_SECONDS = float(
    os.getenv("UCAS_LISTING_DELAY_MAX_SECONDS", "5")
)
UCAS_FEE_DELAY_MIN_SECONDS = float(os.getenv("UCAS_FEE_DELAY_MIN_SECONDS", "3"))
UCAS_FEE_DELAY_START_SECONDS = float(
    os.getenv("UCAS_FEE_DELAY_START_SECONDS", "4")
)
UCAS_FEE_DELAY_MAX_SECONDS = float(os.getenv("UCAS_FEE_DELAY_MAX_SECONDS", "8"))
UCAS_RETRY_BACKOFF_SECONDS = [
    float(item.strip())
    for item in os.getenv("UCAS_RETRY_BACKOFF_SECONDS", "15,35,60").split(",")
    if item.strip()
]
UCAS_SUCCESS_STREAK_TO_SPEED_UP = int(
    os.getenv("UCAS_SUCCESS_STREAK_TO_SPEED_UP", "10")
)
UCAS_DELAY_DECREASE_FACTOR = float(
    os.getenv("UCAS_DELAY_DECREASE_FACTOR", "0.85")
)
UCAS_DELAY_INCREASE_FACTOR = float(
    os.getenv("UCAS_DELAY_INCREASE_FACTOR", "1.5")
)
UCAS_MAX_RETRIES_PER_URL = int(os.getenv("UCAS_MAX_RETRIES_PER_URL", "3"))
UCAS_LISTING_CONCURRENCY = int(os.getenv("UCAS_LISTING_CONCURRENCY", "1"))
UCAS_JOB_CHECKPOINT_DIR = os.getenv("UCAS_JOB_CHECKPOINT_DIR", ".ucas_jobs")
UCAS_JOB_CHECKPOINTING_ENABLED = (
    os.getenv("UCAS_JOB_CHECKPOINTING_ENABLED", "true")
    .strip()
    .lower()
    in {"1", "true", "yes", "on"}
)
# Backwards-compatible aliases for the first UCAS job implementation.
UCAS_JOB_LISTING_DELAY_SECONDS = UCAS_LISTING_DELAY_START_SECONDS
UCAS_JOB_BETWEEN_PHASE_DELAY_SECONDS = float(
    os.getenv("UCAS_JOB_BETWEEN_PHASE_DELAY_SECONDS", "0")
)
UCAS_JOB_FEE_DELAY_SECONDS = UCAS_FEE_DELAY_START_SECONDS
UCAS_JOB_MAX_RETRIES_PER_URL = UCAS_MAX_RETRIES_PER_URL
UCAS_JOB_BACKOFF_SECONDS = UCAS_RETRY_BACKOFF_SECONDS
UCAS_JOB_DETAIL_CONCURRENCY = int(
    os.getenv("UCAS_JOB_DETAIL_CONCURRENCY", str(UCAS_DETAIL_CONCURRENCY))
)
UCAS_JOB_MAX_PAGES = int(os.getenv("UCAS_JOB_MAX_PAGES", str(UCAS_MAX_PAGES)))
UCAS_JOB_MAX_COURSES = int(
    os.getenv("UCAS_JOB_MAX_COURSES", str(UCAS_MAX_COURSES))
)


# ---- Depth-1 crawl config: Phase 1 link analysis only ----

CRAWL_DEFAULT_MAX_PAGES = 20
CRAWL_HARD_MAX_PAGES = 50

# Present now for request compatibility, but not used for detail crawling in Phase 1.
CRAWL_DEFAULT_DELAY_MS = 1500
CRAWL_MIN_DELAY_MS = 800
CRAWL_MAX_DELAY_MS = 5000

# Minimum score for a link to be considered a likely programme detail page.
CRAWL_LINK_SCORE_THRESHOLD = 10


# ---- Phase 1.2 programme candidate config ----

PROGRAMME_CANDIDATE_MIN_CONFIDENCE = 40
PROGRAMME_CANDIDATE_MAX_DEBUG = 300


# ---- Phase 1.3 source page discovery config ----

SOURCE_PAGE_MIN_SCORE = 20
SOURCE_PAGE_ANALYSE_MIN_SCORE = 35
HEALTHY_SEED_PROGRAMME_CANDIDATE_THRESHOLD = int(
    os.getenv("HEALTHY_SEED_PROGRAMME_CANDIDATE_THRESHOLD", "5")
)


DETAIL_SNAPSHOT_INITIAL_STRONG_SCORE = 180
DETAIL_SNAPSHOT_SWITCH_MARGIN = 40
