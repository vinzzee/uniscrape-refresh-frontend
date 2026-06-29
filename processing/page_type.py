from __future__ import annotations

import re
from dataclasses import dataclass, field


def _normalise_url_path(url: str) -> str:
    from urllib.parse import urlparse

    try:
        parsed = urlparse(str(url or ""))
        path = parsed.path or ""
    except Exception:
        path = ""

    path = path.strip().lower()
    if not path.startswith("/"):
        path = "/" + path

    return path


def _url_path_segments(url: str) -> list[str]:
    path = _normalise_url_path(url)
    return [segment for segment in path.strip("/").split("/") if segment]


def _last_url_slug(url: str) -> str:
    segments = _url_path_segments(url)
    return segments[-1] if segments else ""


def _slug_to_words(slug: str) -> list[str]:
    import re

    slug = str(slug or "").lower()
    slug = re.sub(r"[^a-z0-9]+", " ", slug)
    words = [w for w in slug.split() if w]
    return words


UNIVERSAL_PAGE_TYPES = {
    "programme_listing",
    "programme_detail",
    "pagination",
    "faculty_or_subject_category",
    "fee_or_funding",
    "entry_requirements",
    "english_requirements",
    "international_requirements",
    "scholarship",
    "support",
    "news",
    "event",
    "legal",
    "media",
    "blocked_or_error",
    "unknown",
}


@dataclass
class PageTypeClassification:
    page_type: str = "unknown"
    confidence: int = 0
    reason: str = "no strong generic page-type signal"
    signals: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "pageType": self.page_type,
            "confidence": int(self.confidence or 0),
            "reason": self.reason,
            "signals": list(self.signals or []),
        }


def _normalise_text(value: str) -> str:
    return " ".join(str(value or "").split()).strip().lower()


def _joined_page_type_context(
    *,
    url: str = "",
    anchor_text: str = "",
    title: str = "",
    h1: str = "",
    nearby_text: str = "",
    current_page_role: str = "",
) -> str:
    return _normalise_text(
        " ".join(
            [
                str(url or ""),
                str(anchor_text or ""),
                str(title or ""),
                str(h1 or ""),
                str(nearby_text or ""),
                str(current_page_role or ""),
            ]
        )
    )


def _classification(
    page_type: str,
    confidence: int,
    reason: str,
    *signals: str,
) -> PageTypeClassification:
    if page_type not in UNIVERSAL_PAGE_TYPES:
        page_type = "unknown"
    return PageTypeClassification(
        page_type=page_type,
        confidence=max(0, min(100, int(confidence or 0))),
        reason=reason,
        signals=[signal for signal in signals if signal],
    )


def _looks_like_listing_url(url: str) -> bool:
    from urllib.parse import urlparse, parse_qs

    listing_segments = {
        "courses",
        "course",
        "programs",
        "programmes",
        "programme",
        "undergraduate",
        "postgraduate",
        "graduate",
        "degrees",
        "degree",
        "subjects",
        "subject",
        "study",
        "areas",
        "search",
        "results",
        "find-a-course",
        "course-search",
        "programme-search",
        "program-search",
        "online",
        "part-time",
        "full-time",
    }

    listing_query_keys = {
        "level",
        "subject",
        "subjects",
        "keyword",
        "keywords",
        "query",
        "q",
        "search",
        "page",
        "type",
        "location",
        "mode",
    }

    try:
        parsed = urlparse(str(url or ""))
        path = (parsed.path or "").strip("/").lower()
        query = parse_qs(parsed.query or "")
    except Exception:
        return False

    segments = [s for s in path.split("/") if s]

    if not segments:
        return False

    # Exact listing roots like /courses/ or /programmes/
    if len(segments) == 1 and segments[0] in listing_segments:
        return True

    # URLs with subject/category/search structures are usually listing pages.
    if any(seg in {"subjects", "subject", "search", "results", "find-a-course", "course-search", "programme-search", "program-search"} for seg in segments):
        return True

    # Level/category URLs like /courses/undergraduate/ are listing pages.
    if len(segments) >= 2 and segments[-1] in {
        "undergraduate",
        "postgraduate",
        "graduate",
        "online",
        "part-time",
        "full-time",
        "foundation",
        "international",
        "business",
        "arts",
        "design",
        "engineering",
        "computing",
        "law",
        "health",
        "education",
    }:
        previous = segments[-2]
        if previous in {"courses", "course", "programs", "programmes", "programme", "study", "subjects", "subject"}:
            return True

    if any(key.lower() in listing_query_keys for key in query.keys()):
        return True

    return False


def _looks_like_specific_program_slug(url: str) -> bool:
    import re

    slug = _last_url_slug(url)
    if not slug:
        return False

    slug_words = " ".join(_slug_to_words(slug))

    if not slug_words:
        return False

    generic_listing_slugs = {
        "courses",
        "course",
        "programs",
        "programmes",
        "programme",
        "undergraduate",
        "postgraduate",
        "graduate",
        "subjects",
        "subject",
        "search",
        "results",
        "online",
        "part time",
        "full time",
        "business",
        "arts",
        "design",
        "engineering",
        "computing",
        "law",
        "health",
        "education",
    }

    if slug_words in generic_listing_slugs:
        return False

    degree_pattern = re.compile(
        r"\b("
        r"ba|bsc|beng|meng|bba|bcomm|llb|bed|barch|"
        r"ma|msc|mba|mres|mphil|llm|pgdip|pgcert|"
        r"phd|dphil|dba|edd|doctorate|"
        r"fda|hnd|hnc"
        r")\b",
        re.IGNORECASE,
    )

    strong_program_words = {
        "hons",
        "honours",
        "degree",
        "foundation degree",
        "top up",
        "undergraduate degree",
        "postgraduate degree",
    }

    if degree_pattern.search(slug_words):
        return True

    if any(word in slug_words for word in strong_program_words):
        return True

    # Slugs with 4+ meaningful words under /courses/... are often specific programme pages,
    # but this is not enough by itself. It must be confirmed by page content later.
    meaningful_words = [
        w for w in _slug_to_words(slug)
        if w not in {"and", "with", "in", "of", "the", "for", "a", "an"}
    ]

    return len(meaningful_words) >= 4


def classify_universal_page_type(
    url: str = "",
    *,
    anchor_text: str = "",
    title: str = "",
    h1: str = "",
    nearby_text: str = "",
    current_page_role: str = "",
) -> PageTypeClassification:
    """
    Classify a university page into generic crawl-orchestration buckets.

    This deliberately avoids source-specific rules. It is safe to use before
    rendering or model extraction because uncertain pages remain ``unknown``.
    """
    url_str = str(url or "")
    lower_url = url_str.lower()
    path = _normalise_url_path(url_str)
    segments = _url_path_segments(url_str)
    last_slug = _last_url_slug(url_str)
    last_slug_words = " ".join(_slug_to_words(last_slug))
    context = _joined_page_type_context(
        url=url_str,
        anchor_text=anchor_text,
        title=title,
        h1=h1,
        nearby_text=nearby_text,
        current_page_role=current_page_role,
    )
    visible_context = _joined_page_type_context(
        anchor_text=anchor_text,
        title=title,
        h1=h1,
        nearby_text=nearby_text,
        current_page_role=current_page_role,
    )

    if re.search(
        r"\b(404|not found|access denied|forbidden|security check|"
        r"captcha|verify you are human|temporarily unavailable)\b",
        context,
    ):
        return _classification(
            "blocked_or_error",
            95,
            "blocked/error page signal",
            "error text",
        )

    if re.search(
        r"/(privacy|cookies?|terms|conditions|accessibility|legal|"
        r"polic(y|ies)|foi|freedom-of-information)(/|$)",
        lower_url,
    ):
        return _classification("legal", 95, "legal/policy route", "url")

    if re.search(
        r"/(news|blog|press|articles?)(/|$)|\b(news|blog|press release)\b",
        context,
    ):
        return _classification("news", 90, "news/blog route or label", "url/text")

    if re.search(
        r"/(events?|open-days?)(/|$)|\b(event|open day|webinar)\b",
        context,
    ):
        return _classification("event", 90, "event/open-day route or label", "url/text")

    if re.search(
        r"/(media|images?|videos?|gallery|assets?|documents?|downloads?)(/|$)"
        r"|\.(pdf|jpg|jpeg|png|webp|gif|svg|mp4|mp3)(\?|#|$)",
        lower_url,
    ):
        return _classification("media", 90, "media/document route", "url")

    if re.search(
        r"(scholarships?|bursaries|financial-aid|financial aid)",
        context,
    ):
        return _classification("scholarship", 88, "scholarship/funding signal", "url/text")

    if re.search(
        r"(tuition|fees?|funding|finance|costs?|living costs?)",
        context,
    ):
        return _classification("fee_or_funding", 86, "fee/funding signal", "url/text")

    if re.search(
        r"(english[-\s]+language|ielts|toefl|pte|duolingo|cambridge english)",
        context,
    ):
        return _classification(
            "english_requirements",
            88,
            "English-language requirement signal",
            "url/text",
        )

    if re.search(
        r"(international[-\s]+(students?|applicants?|admissions?)|"
        r"country[-\s]+specific|visa)",
        context,
    ):
        return _classification(
            "international_requirements",
            84,
            "international applicant requirement signal",
            "url/text",
        )

    if re.search(
        r"(entry[-\s]+requirements?|admission[-\s]+requirements?|"
        r"admissions? criteria|how to apply)",
        context,
    ):
        return _classification(
            "entry_requirements",
            84,
            "entry/admission requirement signal",
            "url/text",
        )

    if re.search(
        r"/(support|student-life|accommodation|contact|about|apply|"
        r"admissions?|clearing|prospectus)(/|$)",
        lower_url,
    ):
        return _classification("support", 78, "generic support route", "url")

    try:
        from urllib.parse import parse_qs, urlparse

        parsed = urlparse(url_str)
        query = parse_qs(parsed.query or "")
    except Exception:
        query = {}

    if (
        re.search(r"\b(next|previous|prev|page\s+\d+|load more)\b", context)
        or "page" in {key.lower() for key in query.keys()}
    ):
        return _classification("pagination", 78, "pagination signal", "query/text")

    if re.search(
        r"/(facult(y|ies)|schools?|departments?|subjects?|areas?)(/|$)",
        lower_url,
    ):
        return _classification(
            "faculty_or_subject_category",
            78,
            "faculty/subject category route",
            "url",
        )

    listing_text_signal = re.search(
        r"\b(find a course|course search|programme search|program search|"
        r"all courses|all programmes|all programs|browse courses|"
        r"search results)\b",
        context,
    )
    if _looks_like_listing_url(url_str) or listing_text_signal:
        return _classification(
            "programme_listing",
            82 if _looks_like_listing_url(url_str) else 72,
            "programme listing/search signal",
            "url" if _looks_like_listing_url(url_str) else "text",
        )

    award_re = re.compile(
        r"\b(ba|bsc|beng|meng|ma|msc|mba|mres|mphil|llm|phd|dphil|"
        r"dba|edd|fda|hnd|hnc|pgdip|pgcert|bachelor|master|masters|"
        r"doctorate|degree|honours|hons)\b",
        re.IGNORECASE,
    )
    title_detail_signal = bool(award_re.search(visible_context))
    url_detail_signal = bool(
        _looks_like_specific_program_slug(url_str)
        or re.search(
            r"/(courses?|programmes?|programs?|degrees?)/[^/?#]+/?$",
            lower_url,
        )
    )
    broad_category_last_slug = last_slug_words in {
        "undergraduate",
        "postgraduate",
        "graduate",
        "business",
        "arts",
        "engineering",
        "computing",
        "law",
        "health",
        "education",
        "online",
        "part time",
        "full time",
    }
    if url_detail_signal and not broad_category_last_slug:
        confidence = 88 if title_detail_signal else 72
        return _classification(
            "programme_detail",
            confidence,
            (
                "specific programme URL with award/title signal"
                if title_detail_signal
                else "specific programme URL shape"
            ),
            "url",
            "title/text" if title_detail_signal else "",
        )

    if title_detail_signal and segments and len(segments) >= 2:
        return _classification(
            "programme_detail",
            72,
            "programme award signal in visible page context",
            "title/text",
        )

    return _classification("unknown", 0, "no strong generic page-type signal")


def classify_universal_page_type_dict(*args, **kwargs) -> dict:
    return classify_universal_page_type(*args, **kwargs).as_dict()


def infer_url_page_kind(url: str) -> str:
    """
    Infer listing/detail from URL shape only.

    This is used during rendering before full markdown exists, so it must stay
    conservative. It should never classify category URLs like
    /courses/undergraduate/ as detail just because they contain one slug.
    """
    url_str = str(url or "")

    generic = classify_universal_page_type(url_str)
    if generic.page_type == "programme_listing":
        return "listing"

    if generic.page_type == "programme_detail" and generic.confidence >= 75:
        return "detail"

    if _looks_like_listing_url(url_str):
        return "listing"

    if _looks_like_specific_program_slug(url_str):
        return "detail"

    if re.search(r"(course-search|find-a-course|courses/search|programmes/search|programs/search)", url_str.lower()):
        return "listing"

    return "unknown"
