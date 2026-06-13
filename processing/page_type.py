import re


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


def infer_url_page_kind(url: str) -> str:
    """
    Infer listing/detail from URL shape only.

    This is used during rendering before full markdown exists, so it must stay
    conservative. It should never classify category URLs like
    /courses/undergraduate/ as detail just because they contain one slug.
    """
    url_str = str(url or "")

    if _looks_like_listing_url(url_str):
        return "listing"

    if _looks_like_specific_program_slug(url_str):
        return "detail"

    if re.search(r"(course-search|find-a-course|courses/search|programmes/search|programs/search)", url_str.lower()):
        return "listing"

    return "unknown"
