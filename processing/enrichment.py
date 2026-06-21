import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from processing.compaction import split_markdown_into_compaction_sections
from schemas import CanonicalEnrichmentUrl, ScopedEnrichmentRule


ENRICHMENT_PAGE_KEYWORDS = {
    "english_requirements_page": (
        "english language requirements",
        "english requirements",
        "ielts",
        "toefl",
        "pte",
        "duolingo",
        "cambridge",
        "cae",
        "cpe",
        "english proficiency",
    ),
    "entry_requirements_page": (
        "entry requirements",
        "admission requirements",
        "academic requirements",
        "international entry",
        "ucas",
        "tariff points",
        "qualifications",
        "eligibility",
    ),
    "international_entry_requirements_page": (
        "international entry requirements",
        "international entry",
        "international applicants",
        "overseas qualifications",
        "country requirements",
        "country-specific requirements",
    ),
    "fees_page": (
        "tuition fees",
        "course fees",
        "international fees",
        "home fees",
        "fee table",
        "fees",
        "tuition",
        "cost",
    ),
    "funding_page": (
        "funding",
        "financial aid",
        "bursary",
        "scholarship",
    ),
    "general_admissions_page": (
        "how to apply",
        "admissions",
        "application deadline",
        "start dates",
        "intakes",
    ),
    "intake_dates_page": (
        "start dates",
        "intake dates",
        "intakes",
        "course start dates",
        "term dates",
    ),
    "visa_guidance_page": (
        "student visa",
        "visa requirements",
        "international applicant visa",
        "visa guidance",
    ),
    "country_requirements_page": (
        "country requirements",
        "country-specific requirements",
        "overseas qualifications",
        "international qualifications",
    ),
    "regulations_accreditation_page": (
        "programme regulations",
        "program regulations",
        "professional accreditation",
        "accreditation",
        "professional recognition",
    ),
}

ENRICHMENT_REJECT_RE = re.compile(
    r"/(events?|news|blogs?|student-life|campus-life|accommodation|open-days?|"
    r"clubs-and-societies|wellbeing|alumni|staff|contact-us|privacy|legal|"
    r"polic(?:y|ies)|terms|cookies?|social|courses?/(?:online|undergraduate|"
    r"postgraduate|search))(?:/|$|\?)",
    re.IGNORECASE,
)

ENRICHMENT_NEGATIVE_MARKERS = (
    "accommodation",
    "student life",
    "campus life",
    "clubs and societies",
    "wellbeing",
    "alumni stories",
    "staff profile",
    "open day",
    "latest news",
    "research news",
    "contact us",
)

FIELD_KEYWORDS = {
    "fee_international": ("international fee", "international tuition", "overseas fee"),
    "fee_domestic": ("home fee", "uk fee", "domestic fee", "local fee"),
    "fee_eu": ("eu fee", "european union fee"),
    "fees": ("fees", "tuition", "course fee", "annual fee"),
    "entry_ielts": ("ielts",),
    "entry_toefl": ("toefl",),
    "entry_pte": ("pte", "pearson test"),
    "entry_duolingo": ("duolingo",),
    "entry_cambridge": ("cambridge", "cae", "cpe"),
    "ucasEntryRequirements": ("ucas", "tariff points"),
    "entry_requirements_international": (
        "international entry",
        "international applicants",
        "overseas qualifications",
    ),
    "entry_requirements_general": (
        "entry requirements",
        "admission requirements",
        "academic requirements",
        "eligibility",
    ),
    "intake_dates": ("start date", "start dates", "intake", "intakes"),
    "application_deadline": ("application deadline", "apply by", "closing date"),
    "credits": ("credits", "ects", "credit hours"),
}

TRACKING_QUERY_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "utm_name", "gclid", "dclid", "fbclid", "msclkid", "yclid",
    "mc_cid", "mc_eid", "_ga", "_gl", "ref", "referrer",
}

MEANINGFUL_QUERY_PARAM_HINTS = {
    "level", "course", "programme", "program", "campus", "location", "mode",
    "year", "student", "fee", "status", "country", "subject", "study",
}


def canonicalize_enrichment_url(
    url: str,
    page_type_hint: str = "",
) -> CanonicalEnrichmentUrl:
    original = str(url or "").strip()
    try:
        parsed = urlparse(original)
    except Exception:
        return CanonicalEnrichmentUrl(
            originalUrl=original,
            canonicalUrl=original,
            canonicalUrlWithoutHash=original.split("#", 1)[0],
            pageTypeHint=page_type_hint,
        )

    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = host
    if port and not (
        (scheme == "http" and port == 80)
        or (scheme == "https" and port == 443)
    ):
        netloc = f"{host}:{port}"

    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/":
        path = path.rstrip("/")

    preserved_pairs: list[tuple[str, str]] = []
    preserved_names: list[str] = []
    dropped_names: list[str] = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        lower_key = key.lower()
        tracking_only = (
            lower_key in TRACKING_QUERY_PARAMS
            or lower_key.startswith("utm_")
        )
        if tracking_only:
            dropped_names.append(key)
            continue
        preserved_pairs.append((key, value))
        preserved_names.append(key)

    preserved_pairs.sort(key=lambda pair: (pair[0].lower(), pair[1]))
    query = urlencode(preserved_pairs, doseq=True)
    anchor = parsed.fragment or ""
    if netloc:
        base = urlunparse((scheme or "https", netloc, path, "", query, ""))
    else:
        base = path + (f"?{query}" if query else "")
    canonical = f"{base}#{anchor}" if anchor else base
    return CanonicalEnrichmentUrl(
        originalUrl=original,
        canonicalUrl=canonical,
        canonicalUrlWithoutHash=base,
        hash=anchor,
        queryParamsPreserved=preserved_names,
        queryParamsDropped=dropped_names,
        host=host,
        path=path,
        pageTypeHint=page_type_hint,
    )


def enrichment_page_target_fields(page_type: str) -> set[str]:
    if page_type == "fees_page":
        return {"fees", "fee_international", "fee_domestic", "fee_eu", "fee_per", "currency"}
    if page_type == "english_requirements_page":
        return {
            "entry_ielts", "entry_toefl", "entry_pte", "entry_duolingo",
            "entry_cambridge", "entry_other_english",
        }
    if page_type == "entry_requirements_page":
        return {
            "entry_requirements_general", "entry_requirements_international",
            "ucasEntryRequirements",
        }
    if page_type in {
        "international_entry_requirements_page",
        "country_requirements_page",
        "visa_guidance_page",
    }:
        return {
            "entry_requirements_international",
            "entry_requirements_general",
            "ucasEntryRequirements",
            "application_deadline",
        }
    if page_type == "funding_page":
        return {"financial_aid", "scholarship", "scholarship_details"}
    if page_type == "general_admissions_page":
        return {"intake_dates", "application_deadline"}
    if page_type == "intake_dates_page":
        return {"intake_dates", "application_deadline"}
    if page_type == "regulations_accreditation_page":
        return {"accreditation"}
    return set()


def classify_enrichment_candidate(
    *,
    text: str = "",
    url: str = "",
    page_text: str = "",
    headings: list[str] | None = None,
    nearby_anchor_text: str = "",
) -> dict:
    title_text = " ".join(str(text or "").lower().split())
    anchor_text = " ".join(str(nearby_anchor_text or "").lower().split())
    heading_text = " ".join(
        " ".join(str(item or "").lower().split())
        for item in (headings or [])
    )
    full_text = " ".join(str(page_text or "").lower().split())
    url_text = str(url or "").lower()
    blob = " ".join(
        value for value in [
            title_text,
            anchor_text,
            heading_text,
            full_text,
            url_text,
        ] if value
    )
    if not blob:
        return {
            "enrichmentCandidateType": "reject",
            "enrichmentConfidence": 0,
            "enrichmentRejectReason": "no enrichment evidence",
            "enrichmentSelectionReasons": [],
            "matchedKeywords": [],
            "accepted": False,
        }

    hard_negative = ENRICHMENT_REJECT_RE.search(url_text)
    negative_hits = [
        marker for marker in ENRICHMENT_NEGATIVE_MARKERS
        if marker in blob
    ]
    scores: dict[str, int] = {}
    matches: dict[str, list[str]] = {}
    reasons: dict[str, list[str]] = {}
    for page_type, keywords in ENRICHMENT_PAGE_KEYWORDS.items():
        score = 0
        matched: list[str] = []
        type_reasons: list[str] = []
        for keyword in keywords:
            keyword_l = keyword.lower()
            weight = 0
            if keyword_l in title_text or keyword_l in anchor_text:
                weight = 18
                type_reasons.append(f"title/anchor: {keyword}")
            elif keyword_l in url_text:
                weight = 14
                type_reasons.append(f"url: {keyword}")
            elif keyword_l in heading_text:
                weight = 12
                type_reasons.append(f"heading: {keyword}")
            elif keyword_l in full_text:
                weight = 4
                type_reasons.append(f"full-page text: {keyword}")
            if weight:
                score += weight
                matched.append(keyword)
        if (
            page_type == "international_entry_requirements_page"
            and "international entry requirements" in blob
        ):
            score += 20
            type_reasons.append("specific international-entry phrase")
        if (
            page_type == "country_requirements_page"
            and "country-specific requirements" in blob
        ):
            score += 20
            type_reasons.append("specific country-requirements phrase")
        scores[page_type] = score
        matches[page_type] = list(dict.fromkeys(matched))
        reasons[page_type] = list(dict.fromkeys(type_reasons))

    best_type, best_score = max(scores.items(), key=lambda item: item[1])
    strong_positive = best_score >= 18
    if hard_negative and not (best_score >= 36 and len(matches[best_type]) >= 2):
        return {
            "enrichmentCandidateType": "reject",
            "enrichmentConfidence": 0,
            "enrichmentRejectReason": "negative enrichment URL route",
            "enrichmentSelectionReasons": [],
            "matchedKeywords": matches.get(best_type, []),
            "accepted": False,
        }
    if negative_hits and not strong_positive:
        return {
            "enrichmentCandidateType": "reject",
            "enrichmentConfidence": max(0, min(100, best_score * 2)),
            "enrichmentRejectReason": (
                "marketing/support page markers: "
                + ", ".join(negative_hits[:4])
            ),
            "enrichmentSelectionReasons": reasons.get(best_type, []),
            "matchedKeywords": matches.get(best_type, []),
            "accepted": False,
        }
    if best_score < 12:
        return {
            "enrichmentCandidateType": "reject",
            "enrichmentConfidence": max(0, min(100, best_score * 3)),
            "enrichmentRejectReason": "insufficient field-relevant enrichment evidence",
            "enrichmentSelectionReasons": reasons.get(best_type, []),
            "matchedKeywords": matches.get(best_type, []),
            "accepted": False,
        }
    return {
        "enrichmentCandidateType": best_type,
        "enrichmentConfidence": max(1, min(100, 35 + best_score)),
        "enrichmentRejectReason": "",
        "enrichmentSelectionReasons": reasons.get(best_type, [])[:12],
        "matchedKeywords": matches.get(best_type, [])[:12],
        "accepted": True,
    }


def classify_field_enrichment_page_type(text: str = "", url: str = "") -> str:
    result = classify_enrichment_candidate(text=text, url=url)
    return (
        str(result["enrichmentCandidateType"])
        if result.get("accepted")
        else "reject"
    )


def score_field_enrichment_link(
    text: str,
    url: str,
    programme_url: str,
) -> tuple[int, str, list[str], dict]:
    classification = classify_enrichment_candidate(
        text=text,
        url=url,
        nearby_anchor_text=text,
    )
    page_type = str(classification["enrichmentCandidateType"])
    if not classification.get("accepted"):
        return 0, "reject", [], classification

    try:
        source_domain = urlparse(programme_url).netloc.lower().replace("www.", "")
        target_domain = urlparse(url).netloc.lower().replace("www.", "")
        if source_domain and target_domain and source_domain != target_domain:
            classification["accepted"] = False
            classification["enrichmentCandidateType"] = "reject"
            classification["enrichmentRejectReason"] = "cross-domain enrichment URL"
            return 0, "reject", [], classification
    except Exception:
        classification["accepted"] = False
        classification["enrichmentCandidateType"] = "reject"
        classification["enrichmentRejectReason"] = "invalid enrichment URL"
        return 0, "reject", [], classification

    matched = list(classification.get("matchedKeywords") or [])
    score = int(classification.get("enrichmentConfidence") or 0)
    if "#" in url:
        score += 2
    return score, page_type, list(dict.fromkeys(matched))[:10], classification


def select_field_enrichment_links(
    links: list[dict],
    programme_url: str,
    limit: int = 2,
    target_fields: list[str] | None = None,
    diagnostics: dict | None = None,
) -> list[dict]:
    scored = []
    seen = set()
    requested = set(target_fields or [])
    diagnostics = diagnostics if diagnostics is not None else {}
    diagnostics.setdefault("found", 0)
    diagnostics.setdefault("accepted", 0)
    diagnostics.setdefault("rejected", 0)
    diagnostics.setdefault("candidateTypes", {})
    diagnostics.setdefault("rejectReasons", {})
    diagnostics.setdefault("confidence", [])
    diagnostics.setdefault("selectionReasons", [])
    programme_base = str(programme_url or "").split("#", 1)[0].rstrip("/").lower()
    for link in links or []:
        href = str(link.get("href") or "").strip()
        text = " ".join(str(link.get("text") or "").split()).strip()
        if not href:
            continue
        score, page_type, keywords, classification = score_field_enrichment_link(
            text,
            href,
            programme_url,
        )
        canonical = canonicalize_enrichment_url(href, page_type)
        normalized = canonical.canonicalUrlWithoutHash.lower()
        if not normalized or normalized in seen:
            continue
        if normalized == programme_base:
            continue
        seen.add(normalized)
        diagnostics["found"] += 1
        candidate_type = str(
            classification.get("enrichmentCandidateType") or "reject"
        )
        diagnostics["candidateTypes"][candidate_type] = (
            int(diagnostics["candidateTypes"].get(candidate_type, 0)) + 1
        )
        diagnostics["confidence"].append({
            "url": href,
            "type": candidate_type,
            "confidence": int(
                classification.get("enrichmentConfidence") or 0
            ),
        })
        if score <= 0:
            diagnostics["rejected"] += 1
            reject_reason = str(
                classification.get("enrichmentRejectReason")
                or "enrichment score below threshold"
            )
            diagnostics["rejectReasons"][reject_reason] = (
                int(diagnostics["rejectReasons"].get(reject_reason, 0)) + 1
            )
            continue
        fields_for_page = enrichment_page_target_fields(page_type)
        matched_target_fields = sorted(requested & fields_for_page)
        if requested and not matched_target_fields:
            diagnostics["rejected"] += 1
            reject_reason = "candidate does not cover requested missing fields"
            diagnostics["rejectReasons"][reject_reason] = (
                int(diagnostics["rejectReasons"].get(reject_reason, 0)) + 1
            )
            continue
        score += 30 * len(matched_target_fields)
        diagnostics["accepted"] += 1
        diagnostics["selectionReasons"].append({
            "url": href,
            "type": page_type,
            "confidence": int(
                classification.get("enrichmentConfidence") or 0
            ),
            "reasons": list(
                classification.get("enrichmentSelectionReasons") or []
            ),
        })
        scored.append({
            "url": href,
            "canonicalUrl": canonical.canonicalUrl,
            "canonicalUrlWithoutHash": canonical.canonicalUrlWithoutHash,
            "anchorHint": canonical.hash,
            "text": text,
            "pageType": page_type,
            "score": score,
            "matchedKeywords": keywords,
            "targetFields": matched_target_fields,
            "enrichmentCandidateType": page_type,
            "enrichmentConfidence": int(
                classification.get("enrichmentConfidence") or 0
            ),
            "enrichmentRejectReason": "",
            "enrichmentSelectionReasons": list(
                classification.get("enrichmentSelectionReasons") or []
            ),
        })
    scored.sort(key=lambda item: item["score"], reverse=True)
    return scored[:max(0, int(limit))]


def build_cross_programme_enrichment_plan(
    programme_inputs: list[dict],
    *,
    max_links_per_programme: int = 2,
) -> dict:
    """
    Combine programme enrichment needs into one canonical page plan.
    """
    pages: dict[str, dict] = {}
    programme_plans: list[dict] = []
    raw_link_count = 0
    candidate_diagnostics = {
        "found": 0,
        "accepted": 0,
        "rejected": 0,
        "candidateTypes": {},
        "rejectReasons": {},
        "confidence": [],
        "selectionReasons": [],
    }

    for item in programme_inputs or []:
        programme_key = str(item.get("programmeKey") or "")
        target_fields = list(dict.fromkeys(item.get("targetFields") or []))
        selected = (
            select_field_enrichment_links(
                item.get("links") or [],
                str(item.get("programmeUrl") or ""),
                limit=max_links_per_programme,
                target_fields=target_fields,
                diagnostics=candidate_diagnostics,
            )
            if target_fields
            else []
        )
        raw_link_count += len(selected)
        page_keys: list[str] = []
        for link in selected:
            page_type = str(link.get("pageType") or "support_enrichment")
            canonical = canonicalize_enrichment_url(
                str(link.get("url") or ""),
                page_type,
            )
            key = canonical.canonicalUrlWithoutHash
            page = pages.setdefault(key, {
                "cacheKey": key,
                "canonicalUrl": canonical.canonicalUrl,
                "canonicalUrlWithoutHash": canonical.canonicalUrlWithoutHash,
                "sourcePageType": page_type,
                "pageTypeHints": [],
                "originalUrlsSeen": [],
                "anchorsSeen": [],
                "targetFieldsSeen": [],
                "linkedByProgrammes": [],
                "linkedProgrammeNames": [],
                "primaryProgrammeKey": programme_key,
                "selected": True,
                "status": "not_started",
                "rendered": False,
                "expanded": False,
                "rules": [],
                "timings": {},
                "error": "",
                "diagnostics": {},
                "enrichmentCandidateType": str(
                    link.get("enrichmentCandidateType") or page_type
                ),
                "enrichmentConfidence": int(
                    link.get("enrichmentConfidence") or 0
                ),
                "enrichmentRejectReason": str(
                    link.get("enrichmentRejectReason") or ""
                ),
                "enrichmentSelectionReasons": list(
                    link.get("enrichmentSelectionReasons") or []
                ),
            })
            if page_type not in page["pageTypeHints"]:
                page["pageTypeHints"].append(page_type)
            if canonical.originalUrl not in page["originalUrlsSeen"]:
                page["originalUrlsSeen"].append(canonical.originalUrl)
            if canonical.hash and canonical.hash not in page["anchorsSeen"]:
                page["anchorsSeen"].append(canonical.hash)
            for field in link.get("targetFields") or target_fields:
                if field not in page["targetFieldsSeen"]:
                    page["targetFieldsSeen"].append(field)
            if programme_key and programme_key not in page["linkedByProgrammes"]:
                page["linkedByProgrammes"].append(programme_key)
            programme_name = str(item.get("programmeName") or "")
            if programme_name and programme_name not in page["linkedProgrammeNames"]:
                page["linkedProgrammeNames"].append(programme_name)
            page_keys.append(key)

        programme_plans.append({
            **item,
            "selectedLinks": selected,
            "pageKeys": list(dict.fromkeys(page_keys)),
        })

    return {
        "programmes": programme_plans,
        "pages": pages,
        "uniquePagesDiscovered": len(pages),
        "duplicateFetchesAvoided": max(0, raw_link_count - len(pages)),
        "enrichmentCandidatesFound": int(candidate_diagnostics["found"]),
        "enrichmentCandidatesAccepted": int(candidate_diagnostics["accepted"]),
        "enrichmentCandidatesRejected": int(candidate_diagnostics["rejected"]),
        "enrichmentCandidateTypes": dict(candidate_diagnostics["candidateTypes"]),
        "enrichmentRejectReasons": dict(candidate_diagnostics["rejectReasons"]),
        "enrichmentConfidence": list(candidate_diagnostics["confidence"])[:200],
        "enrichmentSelectionReasons": list(
            candidate_diagnostics["selectionReasons"]
        )[:200],
    }


def build_programme_scope_context(
    *,
    candidate_name: str,
    detail_name: str,
    url: str,
    level: str = "",
    location: str = "",
    mode: str = "",
    broad_subject: str = "",
) -> dict:
    name = detail_name or candidate_name
    tokens = _scope_tokens(name)
    slug_tokens = _scope_tokens(urlparse(url).path.replace("/", " "))
    award_match = re.search(
        r"\b(ba|bsc|beng|meng|bba|llb|ma|msc|mba|llm|mres|mphil|phd|"
        r"fda|fdsc|hnd|hnc|foundation|diploma|certificate)\b",
        name,
        re.IGNORECASE,
    )
    academic_year_match = re.search(
        r"\b(20\d{2}(?:[/-]\d{2,4})?)\b",
        f"{name} {url}",
    )
    return {
        "programmeName": name,
        "candidateName": candidate_name,
        "programmeNameTokens": sorted(tokens),
        "programmeUrl": url,
        "programmeSlugTokens": sorted(slug_tokens),
        "level": normalize_scope_level(level or name),
        "award": award_match.group(1).upper() if award_match else "",
        "subject": " ".join(sorted(tokens - {
            "foundation", "diploma", "certificate", "integrated", "year",
        })),
        "broadSubject": broad_subject,
        "campus": location,
        "location": location,
        "mode": mode,
        "academicYear": academic_year_match.group(1) if academic_year_match else "",
    }


def split_enrichment_snippets(markdown: str, max_chars: int = 12000) -> list[dict]:
    """
    Chunk the full enrichment page by semantic section.

    ``max_chars`` is a per-chunk model budget, not a first-N page truncation.
    Every non-empty section is represented so useful requirements/fee tables
    near the end of long policy pages remain available to deterministic parsing.
    """
    snippets = []
    chunk_limit = max(1000, int(max_chars or 12000))
    for section in split_markdown_into_compaction_sections(markdown or ""):
        text = str(section.get("text") or "").strip()
        if len(text) < 20:
            continue
        title = str(section.get("title") or "")
        paragraphs = [
            part.strip()
            for part in re.split(r"\n{2,}", text)
            if part.strip()
        ] or [text]
        chunks: list[str] = []
        current = ""
        for paragraph in paragraphs:
            if len(paragraph) > chunk_limit:
                if current:
                    chunks.append(current)
                    current = ""
                for start in range(0, len(paragraph), chunk_limit):
                    chunks.append(paragraph[start:start + chunk_limit])
                continue
            candidate = f"{current}\n\n{paragraph}".strip() if current else paragraph
            if len(candidate) > chunk_limit and current:
                chunks.append(current)
                current = paragraph
            else:
                current = candidate
        if current:
            chunks.append(current)

        for section_chunk_index, chunk in enumerate(chunks):
            snippets.append({
                "index": len(snippets),
                "sectionIndex": int(section.get("index", 0) or 0),
                "sectionChunkIndex": section_chunk_index,
                "title": title,
                "text": chunk,
            })
    return snippets


def score_enrichment_snippet(snippet: dict, context: dict, page_type: str) -> tuple[int, list[str]]:
    text = f"{snippet.get('title', '')}\n{snippet.get('text', '')}".lower()
    score = 0
    reasons = []
    target_level = normalize_scope_level(context.get("level", ""))
    snippet_level = normalize_scope_level(text)

    page_keywords = ENRICHMENT_PAGE_KEYWORDS.get(page_type, ())
    keyword_hits = [keyword for keyword in page_keywords if keyword in text]
    if keyword_hits:
        score += min(30, len(keyword_hits) * 8)
        reasons.append("target field keywords")

    name_tokens = set(context.get("programmeNameTokens") or [])
    slug_tokens = set(context.get("programmeSlugTokens") or [])
    text_tokens = _scope_tokens(text)
    overlap = (name_tokens | slug_tokens) & text_tokens
    if overlap:
        score += min(50, len(overlap) * 12)
        reasons.append("programme/slug token match")

    if target_level and snippet_level:
        if target_level == snippet_level:
            score += 25
            reasons.append("level match")
        else:
            score -= 80
            reasons.append("different level")

    for field in ["campus", "location", "mode"]:
        value = str(context.get(field) or "").lower().strip()
        if value and value in text:
            score += 12
            reasons.append(f"{field} match")

    if re.search(r"\b(all|every)\s+(undergraduate|postgraduate|courses?|programmes?|students?)\b", text):
        score += 8
        reasons.append("explicit broad applicability")

    return score, list(dict.fromkeys(reasons))


def select_relevant_enrichment_snippets(
    snippets: list[dict],
    context: dict,
    page_type: str,
    max_chars: int = 12000,
    max_snippets: int = 8,
) -> list[dict]:
    ranked = []
    for snippet in snippets or []:
        score, reasons = score_enrichment_snippet(snippet, context, page_type)
        if score <= 0:
            continue
        item = dict(snippet)
        item["score"] = score
        item["matchReasons"] = reasons
        ranked.append(item)
    ranked.sort(key=lambda item: item["score"], reverse=True)

    selected = []
    used = 0
    for item in ranked:
        text = item.get("text", "")
        if used + len(text) > max_chars:
            continue
        selected.append(item)
        used += len(text)
        if len(selected) >= max_snippets:
            break
    return selected


def extract_scoped_rules_from_snippets(
    snippets: list[dict],
    *,
    source_url: str,
    source_page_type: str,
) -> list[ScopedEnrichmentRule]:
    rules = []
    seen = set()
    for snippet in snippets or []:
        for text in _enrichment_rule_blocks(snippet):
            lower = text.lower()
            scope = _infer_scope(text)
            explicit_universal = bool(re.search(
                r"\b(applies to all (?:courses|programmes|students)|"
                r"all (?:courses|programmes|students)|every programme)\b",
                lower,
            ))
            explicit_level_wide = bool(re.search(
                r"\b(?:all|every)\s+(?:undergraduate|postgraduate|doctoral)\s+"
                r"(?:courses|programmes|students)\b",
                lower,
            ))
            scope["appliesUnlessOtherwiseStated"] = (
                "unless otherwise stated" in lower or explicit_level_wide
            )

            extracted = []
            extracted.extend(_extract_test_rules(text))
            extracted.extend(_extract_ucas_rules(text))
            extracted.extend(_extract_fee_rules(text))
            extracted.extend(_extract_date_credit_rules(text))
            if source_page_type == "entry_requirements_page" and re.search(
                r"\b(entry|admission|academic) requirements?\b",
                lower,
            ):
                extracted.append(("entry_requirements_general", text[:1000]))
            if re.search(r"\binternational (entry|applicants?|qualifications?|requirements?)\b", lower):
                extracted.append(("entry_requirements_international", text[:1000]))
            if source_page_type == "regulations_accreditation_page" and re.search(
                r"\b(accreditation|accredited by|professional recognition|"
                r"recognised by|recognized by|prescribed by)\b",
                lower,
            ):
                extracted.append(("accreditation", text[:1000]))

            for field_name, value in extracted:
                normalized = " ".join(str(value or "").split()).strip()
                if not normalized:
                    continue
                key = (field_name, normalized.lower(), str(scope))
                if key in seen:
                    continue
                seen.add(key)
                rules.append(ScopedEnrichmentRule(
                    fieldName=field_name,
                    value=normalized,
                    normalizedValue=normalized,
                    sourceUrl=source_url,
                    sourcePageType=source_page_type,
                    sourceTextSnippet=text[:1500],
                    confidence=4 if scope.get("programmeName") else 3,
                    scope=scope,
                    isUniversal=explicit_universal,
                    needsReview=bool(
                        not explicit_universal
                        and not scope.get("programmeName")
                        and not scope.get("level")
                        and not scope.get("subject")
                    ),
                ))
    return rules


def _enrichment_rule_blocks(snippet: dict) -> list[str]:
    """
    Keep programme/table rows independently scoped.

    Shared headings are prepended to each row, but values from separate rows are
    never collapsed into one rule context.
    """
    raw = str(snippet.get("text") or "").strip()
    if not raw:
        return []
    title = " ".join(str(snippet.get("title") or "").split()).strip()
    lines = [
        " ".join(re.sub(r"^\s*[-*|]+\s*", "", line).split()).strip(" |")
        for line in raw.splitlines()
    ]
    lines = [
        line for line in lines
        if line and not re.fullmatch(r"[-: |]+", line)
    ]
    value_signal = re.compile(
        r"(?:£|€|\$|GBP|EUR|USD|AUD|CAD|\bIELTS\b|\bTOEFL\b|\bPTE\b|"
        r"\bDuolingo\b|\bCambridge\b|\bCAE\b|\bCPE\b|\bUCAS\b|"
        r"\b\d{1,3}\s+(?:ECTS|credits?|credit hours?)\b|"
        r"\b(?:start dates?|intakes?|application deadline|apply by|closing date)\b)",
        re.IGNORECASE,
    )
    value_lines = [line for line in lines if value_signal.search(line)]
    if len(value_lines) >= 2:
        return [
            " ".join(part for part in [title, line] if part).strip()
            for line in value_lines
        ]

    normalized = " ".join(raw.split()).strip()
    if title and title.lower() not in normalized.lower()[: max(200, len(title) + 20)]:
        normalized = f"{title} {normalized}".strip()
    return [normalized] if normalized else []


def match_scoped_enrichment_rule(
    rule: ScopedEnrichmentRule,
    context: dict,
) -> tuple[bool, int, str]:
    scope = dict(rule.scope or {})
    target_level = normalize_scope_level(context.get("level", ""))
    rule_level = normalize_scope_level(scope.get("level", ""))
    if rule_level and target_level and rule_level != target_level:
        return False, 0, f"level conflict: {rule_level} vs {target_level}"

    for key in ["campus", "location", "mode"]:
        rule_value = str(scope.get(key) or "").lower().strip()
        target_value = str(context.get(key) or "").lower().strip()
        if rule_value and target_value and rule_value not in target_value and target_value not in rule_value:
            return False, 0, f"{key} conflict"

    rule_year = str(scope.get("academicYear") or "").lower().strip()
    target_year = str(context.get("academicYear") or "").lower().strip()
    if rule_year and target_year and rule_year != target_year:
        return False, 0, "academic year conflict"

    rule_fee_status = str(scope.get("feeStatus") or "").lower()
    if rule.fieldName == "fee_international" and rule_fee_status in {"home", "uk", "domestic", "local"}:
        return False, 0, "home fee cannot fill international fee"
    if rule.fieldName == "fee_domestic" and rule_fee_status in {"international", "overseas"}:
        return False, 0, "international fee cannot fill home fee"

    target_tokens = set(context.get("programmeNameTokens") or []) | set(
        context.get("programmeSlugTokens") or []
    )
    programme_tokens = set(scope.get("programmeNameTokens") or [])
    subject_tokens = _scope_tokens(scope.get("subject", ""))
    score = int(rule.confidence or 0) * 10
    reasons = []

    if programme_tokens:
        overlap = programme_tokens & target_tokens
        if not overlap:
            return False, 0, "programme-specific rule does not match target programme"
        ratio = len(overlap) / max(1, len(programme_tokens))
        if ratio < 0.5:
            return False, 0, "weak programme-name scope match"
        score += 70
        reasons.append("programme-specific match")
    elif subject_tokens:
        overlap = subject_tokens & target_tokens
        if not overlap:
            return False, 0, "subject scope does not match target programme"
        score += 40
        reasons.append("subject match")

    if rule_level and target_level == rule_level:
        score += 30
        reasons.append("level match")

    level_wide = bool(scope.get("appliesUnlessOtherwiseStated"))
    if not programme_tokens and not subject_tokens:
        if rule.isUniversal:
            score += 20
            reasons.append("explicit universal rule")
        elif rule_level and level_wide:
            score += 15
            reasons.append("explicit level-wide rule")
        else:
            return False, 0, "ambiguous shared rule without explicit scope"

    if rule.needsReview:
        return False, score, "rule marked needs review"
    return True, score, "; ".join(reasons)


def match_scoped_rule_to_programme(
    rule: ScopedEnrichmentRule,
    programme_context: dict,
) -> dict:
    matched, confidence, reason = match_scoped_enrichment_rule(
        rule,
        programme_context,
    )
    if "programme-specific" in reason:
        match_type = "programme_specific"
    elif "subject" in reason:
        match_type = "subject_level"
    elif "level-wide" in reason:
        match_type = "level_wide"
    elif "universal" in reason:
        match_type = "universal"
    else:
        match_type = "none" if not matched else "scoped"
    return {
        "matched": matched,
        "confidence": confidence,
        "matchType": match_type,
        "matchReason": reason,
        "conflicts": [] if matched else [reason],
        "eligibleFields": [rule.fieldName] if matched else [],
        "needsReview": bool(rule.needsReview or not matched),
    }


def normalize_scope_level(value: str) -> str:
    lower = str(value or "").lower()
    if re.search(r"\b(undergraduate|bachelors?|ba|bsc|beng|bba|llb|foundation|fda|fdsc)\b", lower):
        return "undergraduate"
    if re.search(
        r"\b(from beginner to master|masterclass|master your|"
        r"master the basics|professional mastery)\b",
        lower,
    ) and not re.search(r"\b(msc|mba|mres|mphil|llm|meng)\b|(?<![a-z])ma(?![a-z])", lower):
        return ""
    if re.search(
        r"\b(postgraduate|master['’]?s(?: degree)?|msc|meng|mba|llm|mres|"
        r"mphil|pgcert|pgdip)\b|(?<![a-z])ma(?![a-z])",
        lower,
    ):
        return "postgraduate"
    if re.search(r"\b(phd|doctoral|doctorate|dphil)\b", lower):
        return "doctoral"
    return ""


def _scope_tokens(value: str) -> set[str]:
    ignored = {
        "the", "and", "with", "for", "from", "course", "programme", "program",
        "degree", "honours", "hons", "bachelor", "master", "undergraduate",
        "postgraduate", "requirements", "fees", "entry", "language", "english",
        "international", "students", "study", "full", "time", "part", "online",
        "campus", "year", "years", "of", "in", "at", "all",
        "fee", "fees", "tuition", "international", "home", "domestic",
        "overseas", "gbp", "eur", "usd", "aud", "cad", "per",
    }
    return {
        token for token in re.findall(r"[a-z0-9]+", str(value or "").lower())
        if len(token) >= 3 and token not in ignored and not token.isdigit()
    }


def _infer_scope(text: str) -> dict:
    lower = text.lower()
    level = normalize_scope_level(text)
    programme_name = ""
    heading = re.sub(
        r"^#{1,6}\s*",
        "",
        text.split(". ", 1)[0][:180],
    ).strip()
    programme_heading = re.sub(
        r"^\s*(?:(?:international|overseas|home|uk|domestic|eu)\s+)?"
        r"(?:(?:tuition|course)\s+)?fees?\s+",
        "",
        heading,
        flags=re.IGNORECASE,
    )
    programme_match = re.search(
        r"([A-Za-z][A-Za-z0-9 &/'(),.\-]{1,120}?\b"
        r"(?:BA|BSc|BEng|BBA|LLB|MA|MSc|MBA|LLM|PhD|FdA|FdSc|HND|HNC|"
        r"Foundation Degree|Diploma|Certificate)"
        r"(?:\s*\(Hons\))?)\b",
        programme_heading,
        re.IGNORECASE,
    )
    if programme_match:
        programme_name = " ".join(
            programme_match.group(1).replace("|", " ").split()
        ).strip()
    subject = ""
    if programme_name:
        subject = " ".join(sorted(_scope_tokens(programme_name)))
    else:
        subject_match = re.match(
            r"^\s*([A-Za-z][A-Za-z &/\-]{2,100}?)\s+"
            r"(?:UCAS|entry requirements?|admission requirements?|fees?|tuition)\b",
            heading,
            re.IGNORECASE,
        )
        if subject_match:
            subject_candidate = " ".join(subject_match.group(1).split()).strip()
            if normalize_scope_level(subject_candidate) == "":
                subject = subject_candidate

    fee_status = ""
    if re.search(r"\b(international|overseas)\b", lower):
        fee_status = "international"
    elif re.search(r"\b(home|uk|domestic|local)\b", lower):
        fee_status = "home"
    elif re.search(r"\beu\b", lower):
        fee_status = "eu"

    mode = ""
    if "online" in lower or "distance" in lower:
        mode = "online"
    elif "on-campus" in lower or "on campus" in lower:
        mode = "on-campus"

    campus = ""
    campus_match = re.search(
        r"\b([A-Z][A-Za-z .'-]{2,60}\s+Campus)\b",
        text,
    )
    if campus_match:
        campus = " ".join(campus_match.group(1).split())

    return {
        "programmeName": programme_name,
        "programmeNameTokens": sorted(_scope_tokens(programme_name)),
        "level": level,
        "subject": subject,
        "campus": campus,
        "location": campus,
        "mode": mode,
        "feeStatus": fee_status,
        "academicYear": _first_match(
            r"\b(20\d{2}(?:[/-]\d{2,4})?)\b",
            text,
        ),
    }


def _extract_test_rules(text: str) -> list[tuple[str, str]]:
    patterns = {
        "entry_ielts": (
            r"\bIELTS\s+\d+(?:\.\d+)?(?:\s+overall)?"
            r"(?:\s+with\s+no\s+(?:individual\s+)?(?:component|band)\s+below\s+\d+(?:\.\d+)?)?"
        ),
        "entry_toefl": r"\bTOEFL\b[^;\n]{0,120}",
        "entry_pte": r"\b(?:PTE|Pearson Test)[^;\n]{0,120}",
        "entry_duolingo": r"\bDuolingo\b[^;\n]{0,120}",
        "entry_cambridge": r"\b(?:Cambridge|CAE|CPE)\b[^;\n]{0,120}",
    }
    out = []
    for field, pattern in patterns.items():
        match = re.search(pattern, text, re.IGNORECASE)
        if match and re.search(r"\d", match.group(0)):
            out.append((field, match.group(0).strip()))
    return out


def _extract_ucas_rules(text: str) -> list[tuple[str, str]]:
    patterns = [
        r"\b\d{2,3}\s*[-–]\s*\d{2,3}\s+(?:new\s+)?UCAS(?:\s+tariff)?\s+points?\b",
        r"\b\d{2,3}\s+(?:new\s+)?UCAS(?:\s+tariff)?\s+points?\b",
        r"\bUCAS(?:\s+tariff)?\s+(?:points?\s*)?[:\-]?\s*\d{2,3}(?:\s*[-–]\s*\d{2,3})?\b",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return [("ucasEntryRequirements", match.group(0).strip())]
    return []


def _extract_fee_rules(text: str) -> list[tuple[str, str]]:
    currency = r"(?:£|€|\$|GBP|EUR|USD|AUD|CAD)\s?[\d,.]+"
    matches = list(re.finditer(currency, text, re.IGNORECASE))
    out = []
    for match in matches[:6]:
        start = max(0, match.start() - 100)
        end = min(len(text), match.end() + 80)
        context = text[start:end].strip()
        lower = context.lower()
        if re.search(r"\b(international|overseas)\b", lower):
            field = "fee_international"
        elif re.search(r"\b(home|uk|domestic|local)\b", lower):
            field = "fee_domestic"
        elif re.search(r"\beu\b", lower):
            field = "fee_eu"
        else:
            field = "fees"
        out.append((field, context))
    return out


def _extract_date_credit_rules(text: str) -> list[tuple[str, str]]:
    out = []
    credit = re.search(r"\b\d{1,3}\s+(?:ECTS|UK credits?|credits?|credit hours?)\b", text, re.IGNORECASE)
    if credit:
        out.append(("credits", credit.group(0)))
    intake = re.search(
        r"\b(?:start dates?|intakes?)\b[^.;\n]{0,140}",
        text,
        re.IGNORECASE,
    )
    if intake:
        out.append(("intake_dates", intake.group(0)))
    deadline = re.search(
        r"\b(?:application deadline|apply by|closing date)\b[^.;\n]{0,140}",
        text,
        re.IGNORECASE,
    )
    if deadline:
        out.append(("application_deadline", deadline.group(0)))
    return out


def _first_match(pattern: str, value: str) -> str:
    match = re.search(pattern, value or "", re.IGNORECASE)
    return match.group(1) if match else ""
