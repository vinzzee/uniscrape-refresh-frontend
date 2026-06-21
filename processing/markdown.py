import re
import html as html_lib

from config import MAX_EXTRACTION_MARKDOWN_CHARS
from processing.compaction import (
    compact_markdown_for_extraction,
    compact_detail_markdown_for_extraction,
)
from processing.page_type import (
    _last_url_slug,
    _slug_to_words,
    _looks_like_listing_url,
    _looks_like_specific_program_slug,
    infer_url_page_kind,
)
from processing.preparsers import preparse_program_blocks
from schemas import RenderResponse, RenderStats


def text_from_html(html: str, limit: int = 80_000) -> str:
    if not html:
        return ""
    plain = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.IGNORECASE)
    plain = re.sub(r"<style[\s\S]*?</style>", " ", plain, flags=re.IGNORECASE)
    plain = re.sub(r"<noscript[\s\S]*?</noscript>", " ", plain, flags=re.IGNORECASE)
    plain = re.sub(r"<[^>]+>", " ", plain)
    plain = re.sub(r"\s{2,}", " ", plain).strip()
    return plain[:limit] if limit and limit > 0 else plain


def build_extraction_markdown(render_data: RenderResponse, source_url: str) -> str:
    """
    Build extraction markdown from RenderResponse data.

    The ordering is page-type aware:
    - Detail pages prioritise the chosen primary page content first.
    - Listing pages prioritise cards/links and genuine structured records.
    - Captured responses are included only when they contain real program records
      or very strong structured evidence; vendor/script captures are excluded upstream.
    """
    url_kind = infer_url_page_kind(source_url)
    parts: list[str] = []
    parts.append(f"# University program data\n\nSource: {source_url}\n")

    # Keep only genuinely useful captures. Program records are strongest.
    strong_apis = [
        api for api in render_data.capturedApis
        if api.programCount > 0 or (api.hasStrongSignal and api.score >= 45)
    ]
    strong_apis.sort(key=lambda api: (api.programCount > 0, api.score), reverse=True)

    def append_primary_page_content():
        if render_data.text and render_data.text.strip():
            parts.append("# Primary rendered page content\n")
            parts.append(render_data.text.strip())

        if render_data.html and render_data.html.strip():
            plain = text_from_html(
                render_data.html,
                limit=max(MAX_EXTRACTION_MARKDOWN_CHARS * 3, 160_000),
            )
            if plain and len(plain) > 500 and plain not in (render_data.text or ""):
                parts.append("# Primary rendered HTML text\n")
                parts.append(plain)

    def append_program_cards_and_links():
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

    def append_captured_records():
        if not strong_apis:
            return
        parts.append("# Network-captured structured course data\n")
        parts.append("These responses were captured while the page loaded. They are included only when they contain structured programme/course evidence.\n")
        for i, api in enumerate(strong_apis[:5], start=1):
            parts.append(f"## Captured structured response {i}")
            parts.append(f"Endpoint: {api.endpointUrl}")
            parts.append(f"Content-Type: {api.contentType}")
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
                parts.append(f"\n### Useful raw preview\n```text\n{api.bodyPreview[:3000]}\n```\n")

    # Detail pages need real page content before related links/API noise.
    if url_kind == "detail":
        append_primary_page_content()
        append_captured_records()
        append_program_cards_and_links()
    else:
        append_program_cards_and_links()
        append_captured_records()
        append_primary_page_content()

    combined = "\n\n".join(part for part in parts if part and part.strip())
    combined = "\n".join(combined.splitlines())

    return combined


def strip_detail_page_listing_context(markdown: str) -> str:
    """
    Remove listing-only sections from detail-page markdown before sending it to the model.

    This prevents a single programme detail page from returning many programmes just because
    the page navigation/sidebar contains links to other courses.
    """

    if not markdown:
        return markdown

    blocked_headings = {
        "# grouped program cards",
        "# likely program links",
        "# all rendered page links",
        "# rendered page links",
        "# program link candidates",
        "# related program links",
        "# related programmes",
        "# related programs",
        "# related courses",
    }

    lines = markdown.splitlines()
    kept = []
    skipping = False

    for line in lines:
        normalized = line.strip().lower()

        if normalized.startswith("# "):
            skipping = normalized in blocked_headings
            if skipping:
                continue

        if skipping:
            continue

        kept.append(line)

    cleaned = "\n".join(kept).replace("\n\n\n\n", "\n\n").strip()

    return cleaned or markdown


def _count_markdown_program_links(markdown: str) -> int:
    import re

    text = markdown or ""
    matches = re.findall(r"^- \[[^\]]+\]\(https?://[^)]+\)", text, flags=re.MULTILINE)
    if not matches:
        matches = re.findall(r"\[[^\]]+\]\(https?://[^)]+\)", text)

    programish = 0
    for match in matches:
        lower = match.lower()
        if any(token in lower for token in [
            "/courses/",
            "/course/",
            "/programmes/",
            "/programme/",
            "/programs/",
            "/program/",
            "ba ",
            "ba-",
            "bsc",
            "beng",
            "bba",
            "llb",
            "msc",
            "ma ",
            "mba",
            "phd",
            "foundation degree",
            "degree",
        ]):
            programish += 1

    return programish


def _detail_content_score(markdown: str, url: str) -> int:
    import re

    text = (markdown or "").lower()
    score = 0

    detail_phrases = [
        "campus:",
        "intakes:",
        "duration:",
        "study mode:",
        "tuition fees:",
        "funding:",
        "overview",
        "course structure",
        "entry and admissions",
        "entry requirements",
        "english language",
        "ielts",
        "ucas",
        "international baccalaureate",
        "career outlook",
        "modules",
        "what you will study",
        "apply now",
    ]

    for phrase in detail_phrases:
        if phrase in text:
            score += 2

    slug_words = _slug_to_words(_last_url_slug(url))
    ignored = {
        "ba", "bsc", "beng", "bba", "ma", "msc", "mba", "phd", "hons",
        "honours", "degree", "course", "courses", "program", "programme",
        "programmes", "with", "and", "in", "of", "the", "for", "a", "an"
    }

    meaningful_slug_words = [w for w in slug_words if w not in ignored and len(w) >= 3]

    if meaningful_slug_words:
        hits = sum(1 for word in meaningful_slug_words if re.search(r"\b" + re.escape(word) + r"\b", text))
        if hits >= max(1, min(3, len(meaningful_slug_words))):
            score += 8

    # A clear title-like programme name near the top is a strong detail-page signal.
    first_chunk = text[:3500]
    degree_title_patterns = [
        r"\bba\s*\(hons\)\b",
        r"\bbsc\s*\(hons\)\b",
        r"\bma\s*\(hons\)\b",
        r"\bbeng\s*\(hons\)\b",
        r"\bbba\b",
        r"\bmsc\b",
        r"\bmba\b",
        r"\bllm\b",
        r"\bphd\b",
        r"\bfoundation degree\b",
        r"\bhnd\b",
        r"\bhnc\b",
    ]

    if any(re.search(pattern, first_chunk, flags=re.IGNORECASE) for pattern in degree_title_patterns):
        score += 8

    return score


def detect_page_type(markdown: str, url: str = "") -> str:
    """
    Classify a rendered university page as:
    - "detail"  = one primary programme page
    - "listing" = course/programme listing/search/category page
    - "unknown" = not enough evidence

    Important:
    Detail pages must win when a specific programme URL and dominant programme content agree,
    even if the navigation/sidebar contains many other programme links.
    """

    text = (markdown or "").lower()
    url_str = str(url or "")

    listing_url = _looks_like_listing_url(url_str)
    program_slug = _looks_like_specific_program_slug(url_str)
    detail_score = _detail_content_score(markdown, url_str)
    program_link_count = _count_markdown_program_links(markdown)

    grouped_card_count = text.count("## program card")
    likely_links_section = "# likely program links" in text

    listing_text_signals = [
        "find a course",
        "search courses",
        "course search",
        "browse courses",
        "filter by",
        "subject area",
        "all courses",
        "our courses",
        "undergraduate courses",
        "postgraduate courses",
        "load more",
        "show more courses",
    ]

    detail_text_signals = [
        "campus:",
        "intakes:",
        "duration:",
        "study mode:",
        "tuition fees:",
        "funding:",
        "overview",
        "course structure",
        "entry and admissions",
        "entry requirements",
        "career outlook",
    ]

    listing_score = 0
    if listing_url:
        listing_score += 8
    if likely_links_section:
        listing_score += 3
    if program_link_count >= 5:
        listing_score += 4
    if grouped_card_count >= 3:
        listing_score += 6
    listing_score += sum(1 for signal in listing_text_signals if signal in text)

    strong_detail_score = 0
    if program_slug:
        strong_detail_score += 8
    strong_detail_score += detail_score
    strong_detail_score += sum(1 for signal in detail_text_signals if signal in text)

    # Strong detail override:
    # Specific programme-looking URL + real detail content beats nav/sidebar programme links.
    if program_slug and detail_score >= 10:
        return "detail"

    # Exact/category/search URLs should remain listings unless they have overwhelming detail evidence.
    if listing_url and not (program_slug and detail_score >= 14):
        return "listing"

    # A page with many cards/links and weak detail evidence is a listing.
    if listing_score >= 10 and strong_detail_score < 14:
        return "listing"

    # A page with strong detail sections and a programme-like slug is a detail page.
    if program_slug and strong_detail_score >= 12:
        return "detail"

    # A page with strong detail sections but no obvious listing structure can still be detail.
    if strong_detail_score >= 14 and program_link_count < 5:
        return "detail"

    # Many links/cards without a dominant detail signal = listing.
    if program_link_count >= 6 or grouped_card_count >= 3:
        return "listing"
    return "unknown"


def build_detail_markdown_from_html(html: str, url: str) -> str:
    """
    Convert rendered programme detail page HTML into markdown for model extraction.
    """
    markdown, _diagnostics = build_detail_markdown_with_diagnostics(html, url)
    return markdown


def detail_text_from_html(html: str, limit: int = 240_000) -> str:
    """
    Preserve useful detail-page block structure while removing common chrome/noise.

    This intentionally stays dependency-free. The rendered detail fetcher already
    prefers the page's main region, and this provides a second conservative cleanup
    before page-type-aware compaction.
    """
    if not html:
        return ""

    cleaned = str(html)
    cleaned = re.sub(
        r"<(script|style|noscript|svg|canvas|template)[^>]*>[\s\S]*?</\1>",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"<(nav|footer)[^>]*>[\s\S]*?</\1>",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"<[^>]+(?:class|id)=[\"'][^\"']*(?:cookie|newsletter|social|share|chat-widget|"
        r"livechat|breadcrumb|mega-menu|site-nav|site-header|site-footer|related-news|"
        r"related-events)[^\"']*[\"'][^>]*>[\s\S]*?</[^>]+>",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )

    for level in range(1, 7):
        cleaned = re.sub(
            rf"<h{level}[^>]*>([\s\S]*?)</h{level}>",
            lambda match: "\n" + ("#" * min(level + 1, 6)) + " " + match.group(1) + "\n",
            cleaned,
            flags=re.IGNORECASE,
        )

    cleaned = re.sub(r"<li[^>]*>", "\n- ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"</?(p|div|section|article|main|aside|ul|ol|dl|dt|dd|table|thead|tbody|"
        r"tfoot|tr|blockquote|details|summary)[^>]*>",
        "\n",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"<br\s*/?>", "\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html_lib.unescape(cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r" *\n *", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned[:limit] if limit and limit > 0 else cleaned


def build_detail_markdown_with_diagnostics(
    html: str,
    url: str,
    preserve_description: bool = False,
) -> tuple[str, dict]:
    """
    Build compact detail markdown and expose before/after counts for task diagnostics.
    """
    import time

    total_started = time.monotonic()
    cleanup_started = time.monotonic()
    markdown = ""
    text = detail_text_from_html(
        html,
        limit=max(MAX_EXTRACTION_MARKDOWN_CHARS * 3, 160_000),
    )
    html_cleanup_elapsed_ms = int((time.monotonic() - cleanup_started) * 1000)
    conversion_started = time.monotonic()

    try:
        render_response = RenderResponse(
            url=url,
            # The structured detail text above is already derived from this HTML.
            # Avoid appending a second collapsed copy of the same page content.
            html="",
            text=text,
            links=[],
            programLinks=[],
            programCards=[],
            capturedApis=[],
            stats=RenderStats(
                htmlLength=len(html or ""),
                textLength=len(text or ""),
                linkCount=0,
                programLinkCount=0,
                programCardCount=0,
                capturedApiCount=0,
                capturedProgramCount=0,
                paginationPagesFound=0,
                renderTimeMs=0,
                finalPageUrl=url,
            ),
            warnings=[],
            source="phase-2 detail render",
        )
        markdown = build_extraction_markdown(render_response, url)
    except Exception:
        markdown = text or html or ""

    markdown = markdown or ""
    markdown_before_preparser = markdown

    try:
        page_type = detect_page_type(markdown_before_preparser, url)
    except Exception:
        page_type = infer_url_page_kind(url)

    try:
        if page_type == "detail" or infer_url_page_kind(url) == "detail":
            markdown = strip_detail_page_listing_context(markdown_before_preparser)
        elif page_type == "listing":
            markdown = preparse_program_blocks(markdown_before_preparser)
    except Exception:
        markdown = markdown_before_preparser

    markdown = (markdown or "").strip()
    markdown_before_compaction = markdown
    markdown_conversion_elapsed_ms = int((time.monotonic() - conversion_started) * 1000)
    compaction_started = time.monotonic()
    markdown, compaction_diagnostics = compact_detail_markdown_for_extraction(
        markdown,
        max_chars=min(14000, MAX_EXTRACTION_MARKDOWN_CHARS),
        preserve_description=preserve_description,
    )
    markdown_compaction_elapsed_ms = int((time.monotonic() - compaction_started) * 1000)

    return markdown, {
        "pageType": page_type,
        "sourceUsed": "rendered",
        "rawMarkdownChars": len(markdown_before_compaction),
        "compactedMarkdownChars": len(markdown),
        "compactionStrategy": "semantic_detail_sections",
        "chunkCount": max(
            1,
            int((compaction_diagnostics or {}).get("keptSections", 0) or 0),
        ),
        "markdownCharsBeforeCompaction": len(markdown_before_compaction),
        "markdownCharsAfterCompaction": len(markdown),
        "compaction": compaction_diagnostics,
        "htmlCleanupElapsedMs": html_cleanup_elapsed_ms,
        "markdownConversionElapsedMs": markdown_conversion_elapsed_ms,
        "markdownCompactionElapsedMs": markdown_compaction_elapsed_ms,
        "totalElapsedMs": int((time.monotonic() - total_started) * 1000),
    }
