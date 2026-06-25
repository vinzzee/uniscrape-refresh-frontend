"""
Deterministic UCAS source connector.

This module is intentionally isolated from UniScrape's universal rendering,
discovery, enrichment, classification, and model-extraction pipelines. UCAS
requests use static HTTP only and detail pages are inspected only for fees.
"""

from __future__ import annotations

import asyncio
import math
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Iterable, Optional
from urllib.parse import (
    parse_qsl,
    urlencode,
    urljoin,
    urlparse,
    urlunparse,
)

import httpx

from config import (
    UCAS_BACKOFF_BASE_MS,
    UCAS_BACKOFF_MAX_MS,
    UCAS_BASE_DELAY_MS,
    UCAS_CONTINUE_FEES_AFTER_LISTING_RATE_LIMIT,
    UCAS_DETAIL_CONCURRENCY,
    UCAS_DETAIL_DELAY_MS,
    UCAS_HTTP_RETRIES,
    UCAS_HTTP_TIMEOUT_SECONDS,
    UCAS_JITTER_MS,
    UCAS_LISTING_DELAY_MS,
    UCAS_MAX_CONSECUTIVE_429,
    UCAS_MAX_CONSECUTIVE_FAILURES,
    UCAS_MAX_COURSES,
    UCAS_MAX_PAGES,
    USER_AGENT,
)
from schemas import (
    CatalogCourseRow,
    CrawlResponse,
    ExtractedProgram,
    ExtractionResponseMeta,
    ExtractResponse,
)


UCAS_HOSTS = {"ucas.com", "www.ucas.com"}
UCAS_LISTING_PATHS = {
    "/explore/search/courses",
    "/explore/search/all",
    "/explore/search/courses-beta",
}
UCAS_NON_COURSE_LISTING_PATHS = {
    "/explore/search/courses-beta-providers",
}
UCAS_DETAIL_PATH_RE = re.compile(r"^/explore/courses/[^/]+(?:/.*)?$")
UCAS_COURSE_PATH_RE = re.compile(r"^/explore/courses/[^/]+(?:/.*)?$")
TRACKING_QUERY_KEYS = {
    "gclid",
    "fbclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
}
INTERNATIONAL_FEE_RE = re.compile(
    r"\b(international|overseas)\b",
    re.IGNORECASE,
)
HOME_FEE_RE = re.compile(
    r"\b(home|uk|england|scotland|wales|northern ireland|"
    r"channel islands|isle of man|republic of ireland)\b",
    re.IGNORECASE,
)
NO_FEE_PROVIDED_RE = re.compile(
    r"(?:no|not any)\s+fee\s+information\s+(?:has\s+been|was|is)\s+provided|"
    r"fee\s+information\s+(?:has\s+not|hasn['’]t|isn['’]t)\s+been?\s*provided|"
    r"no\s+tuition\s+fees?\s+(?:have\s+been|were|are)\s+provided",
    re.IGNORECASE,
)
OPTION_REQUIRED_RE = re.compile(
    r"(?:select|choose)\s+(?:a\s+)?(?:specific\s+)?course\s+option|"
    r"course\s+option.{0,80}(?:required|fees?|funding)|"
    r"fees?.{0,80}(?:select|choose).{0,40}option",
    re.IGNORECASE | re.DOTALL,
)
FEE_AMOUNT_RE = re.compile(
    r"(?:£|GBP\s*)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)
UCAS_SECURITY_PAGE_RE = re.compile(
    r"cloudflare|just a moment|checking your browser|captcha|"
    r"access denied|forbidden|bot detection|security check|"
    r"unusual traffic|ddos protection|enable javascript and cookies|"
    r"cf-browser-verification|cf-challenge",
    re.IGNORECASE,
)
UCAS_REQUIRED_LISTING_FIELDS = (
    "program_name",
    "program_url",
    "ucas_tariff_raw",
)
UCAS_EXPECTED_LISTING_FIELDS = (
    "university_name",
    "qualification",
    "duration",
    "study_mode",
    "start_date_or_month",
    "location",
)
UCAS_NON_FAILURE_FEE_STATUSES = {
    "fee_found",
    "international_fee_found",
    "same_across_listed_regions",
    "home_fee_fallback",
    "no_fee_provided",
    "option_required",
    "fee_tbc",
    "fee_table_present_no_amount",
    "no_fee_amount_supplied",
}
UCAS_FEE_FAILURE_STATUSES = {
    "fee_fetch_failed",
    "fee_parse_failed",
    "fee_not_attempted_due_to_rate_limit",
    "fee_not_attempted_due_to_listing_block",
}
UCAS_FEE_SKIPPED_STATUSES = {
    "fee_not_attempted_due_to_rate_limit",
    "fee_not_attempted_due_to_listing_block",
}


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _classes(attrs: dict[str, str]) -> set[str]:
    return {
        item
        for item in str(attrs.get("class", "")).split()
        if item
    }


def is_ucas_url(url: str) -> bool:
    """Return true only for the explicitly supported UCAS source routes."""
    try:
        parsed = urlparse(str(url))
    except Exception:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    path = re.sub(r"/+", "/", parsed.path or "/")
    normalized_path = path.rstrip("/") or "/"
    if host not in UCAS_HOSTS:
        return False
    return (
        normalized_path in UCAS_LISTING_PATHS
        or normalized_path in UCAS_NON_COURSE_LISTING_PATHS
        or bool(UCAS_DETAIL_PATH_RE.match(normalized_path))
    )


def ucas_seed_type(url: str) -> Optional[str]:
    if not is_ucas_url(url):
        return None
    path = (urlparse(str(url)).path or "/").rstrip("/") or "/"
    if path in UCAS_LISTING_PATHS:
        return "listing"
    if path in UCAS_NON_COURSE_LISTING_PATHS:
        return "provider_search"
    return "detail"


def build_ucas_page_url(seed_url: str, page_number: int) -> str:
    """Set the UCAS page number while preserving every other query value."""
    parsed = urlparse(str(seed_url))
    query_items = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() != "page"
    ]
    query_items.append(("page", str(max(1, int(page_number)))))
    return urlunparse(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parsed.params,
            urlencode(query_items, doseq=True),
            "",
        )
    )


def normalize_ucas_listing_seed_url(seed_url: str) -> str:
    """Normalize a supported UCAS listing seed to page 1."""
    return build_ucas_page_url(seed_url, 1)


def initial_ucas_page(seed_url: str) -> int:
    for key, value in parse_qsl(
        urlparse(str(seed_url)).query,
        keep_blank_values=True,
    ):
        if key.lower() != "page":
            continue
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return 1
    return 1


def normalize_ucas_course_url(url: str, base_url: str = "") -> str:
    """
    Normalize a UCAS course URL for deduplication.

    Material option identifiers remain in the sorted query string. Only
    conventional tracking parameters are removed.
    """
    absolute = urljoin(base_url or "https://www.ucas.com/", str(url or ""))
    parsed = urlparse(absolute)
    host = (parsed.hostname or "").lower().rstrip(".")
    if host == "ucas.com":
        host = "www.ucas.com"
    netloc = host
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    path = re.sub(r"/+", "/", parsed.path or "/")
    if path != "/":
        path = path.rstrip("/")
    query_items = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        key_l = key.lower()
        if key_l.startswith("utm_") or key_l in TRACKING_QUERY_KEYS:
            continue
        query_items.append((key, value))
    query_items.sort(key=lambda item: (item[0].lower(), item[1]))
    return urlunparse(
        (
            (parsed.scheme or "https").lower(),
            netloc,
            path,
            "",
            urlencode(query_items, doseq=True),
            "",
        )
    )


def deduplicate_ucas_rows(
    rows: Iterable["UcasCourseRecord"],
) -> list["UcasCourseRecord"]:
    deduplicated: list[UcasCourseRecord] = []
    seen: set[str] = set()
    for row in rows:
        normalized = normalize_ucas_course_url(
            row.program_url,
            row.source_listing_url,
        )
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        row.program_url = normalized
        deduplicated.append(row)
    return deduplicated


def parse_ucas_tariff(raw_text: str) -> tuple[Optional[int], Optional[int]]:
    raw = str(raw_text or "").strip()
    if not raw or raw.lower() in {"n/a", "na", "not available", "not accepted"}:
        return None, None
    match = re.fullmatch(
        r"\s*(\d{1,3})(?:\s*[-–—]\s*(\d{1,3}))?\s*(?:points?)?\s*",
        raw,
        flags=re.IGNORECASE,
    )
    if not match:
        return None, None
    minimum = int(match.group(1))
    maximum = int(match.group(2) or match.group(1))
    if minimum > maximum:
        return None, None
    return minimum, maximum


def parse_ucas_expected_result_count(text_or_html: str) -> Optional[int]:
    """
    Parse an exact UCAS result count from visible result-count wording.

    Patterns are deliberately narrow to avoid confusing unrelated numbers
    such as tuition amounts, years, or navigation counts with course totals.
    """
    parser = _PageSignalParser()
    parser.feed(str(text_or_html or ""))
    visible_text = _clean_text(" ".join(parser.text_parts))
    if not visible_text:
        visible_text = _clean_text(str(text_or_html or ""))

    patterns = (
        r"\bShowing\s+\d[\d,]*\s*(?:-|–|—|to)\s*\d[\d,]*\s+of\s+(\d[\d,]*)\b",
        r"\bShow\s+(\d[\d,]*)\s+Courses?\b",
    )
    for pattern in patterns:
        match = re.search(pattern, visible_text, flags=re.IGNORECASE)
        if not match:
            continue
        try:
            return int(match.group(1).replace(",", ""))
        except ValueError:
            continue
    for text_part in parser.text_parts:
        match = re.fullmatch(
            r"\s*(\d[\d,]*)\s+Courses?\s*",
            text_part,
            flags=re.IGNORECASE,
        )
        if not match:
            continue
        try:
            return int(match.group(1).replace(",", ""))
        except ValueError:
            continue
    match = re.search(
        r"\b(\d[\d,]*)\s+results?\b",
        visible_text,
        flags=re.IGNORECASE,
    )
    if match:
        try:
            return int(match.group(1).replace(",", ""))
        except ValueError:
            pass
    return None


@dataclass
class _HtmlNode:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list["_HtmlNode"] = field(default_factory=list)
    text_parts: list[str] = field(default_factory=list)

    def text(self, normalize: bool = True) -> str:
        parts = list(self.text_parts)
        for child in self.children:
            parts.append(child.text(normalize=False))
        value = " ".join(part for part in parts if part)
        return _clean_text(value) if normalize else value.strip()

    def descendants(self, tag: str = "") -> Iterable["_HtmlNode"]:
        for child in self.children:
            if not tag or child.tag == tag:
                yield child
            yield from child.descendants(tag)


class _ArticleTreeParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.articles: list[_HtmlNode] = []
        self._stack: list[_HtmlNode] = []

    def handle_starttag(self, tag, attrs):
        attr_map = {str(key): str(value or "") for key, value in attrs}
        if not self._stack:
            if tag != "article":
                return
            self._stack = [_HtmlNode(tag=tag, attrs=attr_map)]
            return
        node = _HtmlNode(tag=tag, attrs=attr_map)
        self._stack[-1].children.append(node)
        if tag not in {"br", "img", "input", "meta", "link", "hr", "source"}:
            self._stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if self._stack and self._stack[-1].tag == tag and tag == "article":
            self.handle_endtag(tag)

    def handle_data(self, data):
        if self._stack and data:
            self._stack[-1].text_parts.append(data)

    def handle_endtag(self, tag):
        if not self._stack:
            return
        matching_index = None
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index].tag == tag:
                matching_index = index
                break
        if matching_index is None:
            return
        root_closed = matching_index == 0
        root = self._stack[0]
        del self._stack[matching_index:]
        if root_closed:
            self.articles.append(root)
            self._stack = []


class _PageSignalParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text_parts: list[str] = []
        self.links: list[dict[str, str]] = []
        self._active_link_indexes: list[int] = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        attr_map = {str(key): str(value or "") for key, value in attrs}
        href = attr_map.get("href", "")
        if href:
            attr_map["_text"] = ""
            self.links.append(attr_map)
            self._active_link_indexes.append(len(self.links) - 1)

    def handle_data(self, data):
        if data and data.strip():
            self.text_parts.append(data.strip())
            if self._active_link_indexes:
                index = self._active_link_indexes[-1]
                existing = self.links[index].get("_text", "")
                self.links[index]["_text"] = _clean_text(
                    f"{existing} {data}"
                )

    def handle_endtag(self, tag):
        if tag == "a" and self._active_link_indexes:
            self._active_link_indexes.pop()


def _nodes_with_class(root: _HtmlNode, fragment: str) -> list[_HtmlNode]:
    fragment_l = fragment.lower()
    return [
        node
        for node in root.descendants()
        if any(fragment_l in item.lower() for item in _classes(node.attrs))
    ]


def _first_text_by_class(root: _HtmlNode, fragment: str) -> str:
    for node in _nodes_with_class(root, fragment):
        value = node.text()
        if value:
            return value
    return ""


def _course_link_from_article(
    article: _HtmlNode,
) -> tuple[str, str]:
    for node in article.descendants("a"):
        href = node.attrs.get("href", "")
        try:
            path = urlparse(href).path
        except Exception:
            path = ""
        if not UCAS_COURSE_PATH_RE.match(path or ""):
            continue
        title = node.attrs.get("title", "").strip() or node.text()
        return href, _clean_text(title)
    return "", ""


def _detail_parts(article: _HtmlNode) -> list[str]:
    for container in _nodes_with_class(article, "course-display__top-details"):
        spans = [
            child.text()
            for child in container.descendants("span")
            if child.text()
        ]
        if spans:
            return [
                re.sub(r"\s*[·•]\s*$", "", item).strip()
                for item in spans
                if item.strip()
            ]
        text = container.text()
        if text:
            return [
                _clean_text(item)
                for item in re.split(r"\s*[·•]\s*", text)
                if _clean_text(item)
            ]
    return []


def _tariff_text(article: _HtmlNode) -> str:
    for node in _nodes_with_class(article, "tariff"):
        text = node.text(normalize=False).strip()
        match = re.search(
            r"UCAS\s+Tariff\s*:\s*(.*)",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if match:
            return match.group(1).strip()
    text = article.text(normalize=False)
    match = re.search(
        r"UCAS\s+Tariff\s*:\s*([^\r\n<]+)",
        text,
        flags=re.IGNORECASE,
    )
    return match.group(1).strip() if match else ""


def _qualification_level(qualification: str) -> str:
    value = _clean_text(qualification).lower()
    if re.search(r"\b(ba|bsc|beng|llb|bachelor|foundation degree|fda|fdsc)\b", value):
        return "Bachelors"
    if re.search(r"\b(ma|msc|meng|llm|mba|mres|master)\b", value):
        return "Masters"
    if re.search(r"\b(phd|dphil|doctorate|doctoral)\b", value):
        return "PhD"
    if re.search(r"\b(foundation|certificate|diploma|hnd|hnc)\b", value):
        return "Other"
    return "Unknown"


@dataclass
class UcasFeeData:
    international_fee_raw: str = ""
    international_fee_amount: Optional[float] = None
    home_fee_raw: str = ""
    home_fee_amount: Optional[float] = None
    preferred_fee_raw: str = ""
    preferred_fee_amount: Optional[float] = None
    preferred_fee_type: str = ""
    fee_status: str = "fee_parse_failed"
    fee_basis: str = ""
    fee_notes: str = ""
    raw_fee_rows: list[dict] = field(default_factory=list)
    parser_warnings: list[str] = field(default_factory=list)


@dataclass
class UcasCourseRecord:
    program_name: str = ""
    university_name: str = ""
    program_url: str = ""
    qualification: str = ""
    duration: str = ""
    study_mode: str = ""
    start_date_or_month: str = ""
    location: str = ""
    awarded_by: str = ""
    ucas_tariff_raw: str = ""
    ucas_tariff_min: Optional[int] = None
    ucas_tariff_max: Optional[int] = None
    ucas_tariff_source: str = ""
    listing_page_number: Optional[int] = None
    source_listing_url: str = ""
    detail_url: str = ""
    fee_fetch_status: str = "not_attempted"
    validation_errors: list[str] = field(default_factory=list)
    validation_warnings: list[str] = field(default_factory=list)
    fee: UcasFeeData = field(default_factory=UcasFeeData)

    def to_catalog_row(self) -> CatalogCourseRow:
        extras = {
            "program_name": self.program_name,
            "university_name": self.university_name,
            "program_url": self.program_url,
            "qualification": self.qualification,
            "study_mode": self.study_mode,
            "start_date_or_month": self.start_date_or_month,
            "awarded_by": self.awarded_by,
            "ucas_tariff_raw": self.ucas_tariff_raw,
            "ucas_tariff_min": self.ucas_tariff_min,
            "ucas_tariff_max": self.ucas_tariff_max,
            "ucas_tariff_source": self.ucas_tariff_source,
            "listing_page_number": self.listing_page_number,
            "source_listing_url": self.source_listing_url,
            "detail_url": self.detail_url or self.program_url,
            "fee_fetch_status": self.fee_fetch_status,
            "international_fee_raw": self.fee.international_fee_raw,
            "international_fee_amount": self.fee.international_fee_amount,
            "home_fee_raw": self.fee.home_fee_raw,
            "home_fee_amount": self.fee.home_fee_amount,
            "preferred_fee_raw": self.fee.preferred_fee_raw,
            "preferred_fee_amount": self.fee.preferred_fee_amount,
            "preferred_fee_type": self.fee.preferred_fee_type,
            "fee_status": self.fee.fee_status,
            "fee_basis": self.fee.fee_basis,
            "fee_notes": self.fee.fee_notes,
            "raw_fee_rows": self.fee.raw_fee_rows,
            "fee_parser_warnings": self.fee.parser_warnings,
            "parser_warnings": (
                list(self.validation_warnings)
                + list(self.fee.parser_warnings)
            ),
            "ucas_validation_errors": self.validation_errors,
            "ucas_validation_warnings": self.validation_warnings,
        }
        return CatalogCourseRow(
            courseName=self.program_name,
            universityName=self.university_name,
            courseUrl=self.program_url,
            levelOfStudy=_qualification_level(self.qualification),
            duration=self.duration,
            fees=self.fee.preferred_fee_raw,
            location=self.location,
            modeOfStudy=self.study_mode,
            ucasEntryRequirements=self.ucas_tariff_raw,
            **extras,
        )

    def to_programme_row(self) -> ExtractedProgram:
        catalog_data = self.to_catalog_row().model_dump()
        return ExtractedProgram(
            name=self.program_name,
            url=self.program_url,
            programName=self.program_name,
            programmeName=self.program_name,
            universityName=self.university_name,
            programUrl=self.program_url,
            programmeUrl=self.program_url,
            level=_qualification_level(self.qualification),
            location=self.location,
            mode=self.study_mode,
            duration=self.duration,
            intake_dates=self.start_date_or_month,
            fee_international=self.fee.international_fee_raw,
            fee_domestic=self.fee.home_fee_raw,
            fee_per=self.fee.fee_basis,
            fees=self.fee.preferred_fee_raw,
            ucasEntryRequirements=self.ucas_tariff_raw,
            **{
                key: value
                for key, value in catalog_data.items()
                if key
                not in {
                    "courseName",
                    "universityName",
                    "courseUrl",
                    "levelOfStudy",
                    "duration",
                    "fees",
                    "location",
                    "modeOfStudy",
                    "ucasEntryRequirements",
                }
            },
        )


@dataclass
class UcasListingParseResult:
    rows: list[UcasCourseRecord] = field(default_factory=list)
    current_page: Optional[int] = None
    current_page_from_signal: bool = False
    last_page: Optional[int] = None
    expected_result_count: Optional[int] = None
    pagination_page_numbers: list[int] = field(default_factory=list)
    pagination_page_urls: dict[int, str] = field(default_factory=dict)
    next_page_number: Optional[int] = None
    pagination_signal_source: str = ""
    cards_seen: int = 0
    cards_without_rows: int = 0
    parser_warnings: list[str] = field(default_factory=list)
    parser_errors: list[str] = field(default_factory=list)


def parse_ucas_listing_page(
    html: str,
    source_url: str,
    page_number: int,
) -> UcasListingParseResult:
    """Parse server-rendered UCAS course cards without generic discovery."""
    parser = _ArticleTreeParser()
    parser.feed(str(html or ""))
    rows: list[UcasCourseRecord] = []
    cards_seen = 0
    cards_without_rows = 0
    parser_errors: list[str] = []

    for article_index, article in enumerate(parser.articles, start=1):
        href, linked_title = _course_link_from_article(article)
        looks_like_course_card = bool(
            href
            or _nodes_with_class(article, "course-display")
            or _nodes_with_class(article, "card--course")
        )
        if not looks_like_course_card:
            continue
        cards_seen += 1
        if not href:
            cards_without_rows += 1
            parser_errors.append(
                f"Course card {article_index} did not contain a UCAS course URL."
            )
            continue
        program_name = (
            _first_text_by_class(article, "header__text")
            or linked_title
        )
        provider = _first_text_by_class(article, "course-display__provider")
        location = _first_text_by_class(
            article,
            "course-display__base-details",
        )
        details = _detail_parts(article)
        qualification = details[0] if len(details) > 0 else ""
        duration = details[1] if len(details) > 1 else ""
        study_mode = details[2] if len(details) > 2 else ""
        start_date = details[3] if len(details) > 3 else ""
        tariff_raw = _tariff_text(article)
        tariff_min, tariff_max = parse_ucas_tariff(tariff_raw)
        rows.append(
            UcasCourseRecord(
                program_name=program_name,
                university_name=provider,
                program_url=normalize_ucas_course_url(href, source_url),
                qualification=qualification,
                duration=duration,
                study_mode=study_mode,
                start_date_or_month=start_date,
                location=location,
                ucas_tariff_raw=tariff_raw,
                ucas_tariff_min=tariff_min,
                ucas_tariff_max=tariff_max,
                listing_page_number=page_number,
                source_listing_url=source_url,
                detail_url=normalize_ucas_course_url(href, source_url),
            )
        )

    signal_parser = _PageSignalParser()
    signal_parser.feed(str(html or ""))
    visible_text = _clean_text(" ".join(signal_parser.text_parts))
    current_page = page_number
    last_page = None
    pagination_page_urls: dict[int, str] = {}
    next_page_number: Optional[int] = None
    pagination_signal_source = ""
    parser_warnings: list[str] = []
    page_signal = re.search(
        r"\bPage\s+(\d+)\s+of\s+(\d+)\b",
        visible_text,
        flags=re.IGNORECASE,
    )
    if page_signal:
        current_page = int(page_signal.group(1))
        last_page = int(page_signal.group(2))
        pagination_signal_source = "page_x_of_y"
    linked_last_pages = []
    for link in signal_parser.links:
        href = link.get("href", "")
        absolute_url = urljoin(source_url, href)
        parsed_link = urlparse(absolute_url)
        link_path = re.sub(r"/+", "/", parsed_link.path or "/").rstrip("/")
        source_path = re.sub(
            r"/+",
            "/",
            urlparse(source_url).path or "/",
        ).rstrip("/")
        if link_path != source_path:
            continue
        linked_page_number = None
        for key, value in parse_qsl(
            parsed_link.query,
            keep_blank_values=True,
        ):
            if key.lower() == "page" and str(value).isdigit():
                linked_page_number = max(1, int(value))
                break
        if linked_page_number is None:
            continue
        # Use the page number exposed by UCAS, but reconstruct from the seed
        # URL so provider/refinement filters cannot disappear from a relative
        # pagination href such as "?page=2".
        pagination_page_urls[linked_page_number] = build_ucas_page_url(
            source_url,
            linked_page_number,
        )
        link_signal = " ".join(
            [
                link.get("rel", ""),
                link.get("aria-label", ""),
                link.get("title", ""),
                link.get("_text", ""),
            ]
        )
        if re.search(r"\blast\b", link_signal, re.IGNORECASE):
            linked_last_pages.append(linked_page_number)
        if (
            re.search(r"\bnext\b", link_signal, re.IGNORECASE)
            or linked_page_number == current_page + 1
        ):
            if (
                next_page_number is None
                or linked_page_number < next_page_number
            ):
                next_page_number = linked_page_number
    if linked_last_pages:
        last_page = max(last_page or 0, max(linked_last_pages))
    if pagination_page_urls:
        pagination_signal_source = "explicit_links"
        if (
            last_page is None
            and next_page_number is None
            and len(pagination_page_urls) >= 2
            and current_page == max(pagination_page_urls)
        ):
            last_page = current_page
            pagination_signal_source = "explicit_links_no_next"

    return UcasListingParseResult(
        rows=rows,
        current_page=current_page,
        current_page_from_signal=bool(page_signal),
        last_page=last_page,
        expected_result_count=parse_ucas_expected_result_count(html),
        pagination_page_numbers=sorted(pagination_page_urls),
        pagination_page_urls=pagination_page_urls,
        next_page_number=next_page_number,
        pagination_signal_source=pagination_signal_source,
        cards_seen=cards_seen,
        cards_without_rows=cards_without_rows,
        parser_warnings=parser_warnings,
        parser_errors=parser_errors,
    )


class _SelectedSectionParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root: Optional[_HtmlNode] = None
        self._stack: list[_HtmlNode] = []

    def handle_starttag(self, tag, attrs):
        attr_map = {str(key): str(value or "") for key, value in attrs}
        if not self._stack:
            if attr_map.get("id", "").lower() != "fees-and-funding":
                return
            self.root = _HtmlNode(tag=tag, attrs=attr_map)
            self._stack = [self.root]
            return
        node = _HtmlNode(tag=tag, attrs=attr_map)
        self._stack[-1].children.append(node)
        if tag not in {"br", "img", "input", "meta", "link", "hr", "source"}:
            self._stack.append(node)

    def handle_data(self, data):
        if self._stack and data:
            self._stack[-1].text_parts.append(data)

    def handle_endtag(self, tag):
        if not self._stack:
            return
        matching_index = None
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index].tag == tag:
                matching_index = index
                break
        if matching_index is None:
            return
        del self._stack[matching_index:]


class _FragmentTreeParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _HtmlNode(tag="fragment")
        self._stack = [self.root]

    def handle_starttag(self, tag, attrs):
        attr_map = {str(key): str(value or "") for key, value in attrs}
        node = _HtmlNode(tag=tag, attrs=attr_map)
        self._stack[-1].children.append(node)
        if tag not in {"br", "img", "input", "meta", "link", "hr", "source"}:
            self._stack.append(node)

    def handle_data(self, data):
        if data:
            self._stack[-1].text_parts.append(data)

    def handle_endtag(self, tag):
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == tag:
                del self._stack[index:]
                return


def _fee_section_root(html: str) -> Optional[_HtmlNode]:
    selected = _SelectedSectionParser()
    selected.feed(str(html or ""))
    if selected.root is not None:
        return selected.root

    source = str(html or "")
    matches = list(
        re.finditer(
            r"Fees\s+(?:and|&amp;|&)\s+funding",
            source,
            flags=re.IGNORECASE,
        )
    )
    if not matches:
        return None
    start = matches[-1].start()
    end = len(source)
    stop_match = re.search(
        r"(?:Course\s+contact\s+details|Contact\s+information|"
        r"Related\s+courses|Provider\s+information)",
        source[start + 1 :],
        flags=re.IGNORECASE,
    )
    if stop_match:
        end = start + 1 + stop_match.start()
    fragment = _FragmentTreeParser()
    fragment.feed(source[start:end])
    return fragment.root


def _parse_fee_amount(raw: str) -> Optional[float]:
    values = []
    for match in FEE_AMOUNT_RE.finditer(str(raw or "")):
        try:
            values.append(float(match.group(1).replace(",", "")))
        except ValueError:
            continue
    unique_values = sorted(set(values))
    if len(unique_values) != 1:
        return None
    value = unique_values[0]
    return int(value) if value.is_integer() else value


def _row_from_cells(cells: list[str]) -> Optional[dict]:
    cleaned = [item.strip() for item in cells if item.strip()]
    if len(cleaned) < 2:
        return None
    fee_index = next(
        (
            index
            for index, value in enumerate(cleaned)
            if FEE_AMOUNT_RE.search(value)
        ),
        None,
    )
    if fee_index is None:
        return None
    label = cleaned[0] if fee_index != 0 else ""
    fee_raw = cleaned[fee_index]
    year = cleaned[fee_index + 1] if fee_index + 1 < len(cleaned) else ""
    return {
        "label": label,
        "fee_raw": fee_raw,
        "fee_amount": _parse_fee_amount(fee_raw),
        "year": year,
        "raw": " | ".join(cleaned),
    }


def _extract_fee_rows(root: _HtmlNode) -> list[dict]:
    rows: list[dict] = []

    for tr in root.descendants("tr"):
        cells = [
            cell.text(normalize=False).strip()
            for cell in tr.descendants()
            if cell.tag in {"td", "th"}
        ]
        parsed = _row_from_cells(cells)
        if parsed:
            rows.append(parsed)

    definition_terms = list(root.descendants("dt"))
    definition_values = list(root.descendants("dd"))
    for term, value in zip(definition_terms, definition_values):
        parsed = _row_from_cells(
            [term.text(normalize=False), value.text(normalize=False)]
        )
        if parsed:
            rows.append(parsed)

    if not rows:
        # Conservative markup-drift fallback: inspect only compact elements
        # explicitly marked as fee/tuition rows. Never scan arbitrary prose,
        # because sponsorship and scholarship amounts also appear in this
        # section and are not course tuition fee rows.
        for node in root.descendants():
            class_blob = " ".join(_classes(node.attrs)).lower()
            if not re.search(r"(?:^|[-_])(fee|tuition)(?:[-_]|$)", class_blob):
                continue
            text = node.text()
            if not text or len(text) > 250 or not FEE_AMOUNT_RE.search(text):
                continue
            if not (
                INTERNATIONAL_FEE_RE.search(text)
                or HOME_FEE_RE.search(text)
            ):
                continue
            label = re.split(
                r"(?:£|GBP\s*)",
                text,
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0].strip(" :-")
            parsed = _row_from_cells([label or "Fee", text])
            if parsed:
                rows.append(parsed)

    deduplicated: list[dict] = []
    seen: set[tuple] = set()
    for row in rows:
        key = (
            _clean_text(row.get("label", "")).lower(),
            _clean_text(row.get("fee_raw", "")).lower(),
            _clean_text(row.get("year", "")).lower(),
        )
        if key in seen:
            continue
        seen.add(key)
        deduplicated.append(row)
    return deduplicated


def _fee_table_or_labeled_fee_area_present(root: _HtmlNode) -> bool:
    for table in root.descendants("table"):
        text = table.text()
        if re.search(r"\b(fee|tuition|home|international|overseas)\b", text, re.IGNORECASE):
            return True
    for node in root.descendants():
        class_blob = " ".join(_classes(node.attrs)).lower()
        node_id = str(node.attrs.get("id", "") or "").lower()
        if re.search(r"(fee|tuition)", f"{class_blob} {node_id}"):
            return True
    return bool(
        re.search(
            r"\b(tuition\s+fees?|course\s+fees?|fees?\s+for\s+this\s+course)\b",
            root.text(),
            re.IGNORECASE,
        )
    )


def _visible_text_parts(root: _HtmlNode) -> Iterable[str]:
    for part in root.text_parts:
        if part:
            yield part
    for child in root.children:
        yield from _visible_text_parts(child)


def _fee_basis(root_text: str) -> str:
    if re.search(r"\bper\s+year\b", root_text, re.IGNORECASE):
        return "per_year"
    if re.search(r"\bper\s+term\b", root_text, re.IGNORECASE):
        return "per_term"
    if re.search(r"\bwhole\s+course\b|\btotal\s+course\b", root_text, re.IGNORECASE):
        return "whole_course"
    return ""


def parse_ucas_fee_page(html: str) -> UcasFeeData:
    """Parse fee rows only from the bounded UCAS Fees and funding section."""
    root = _fee_section_root(html)
    if root is None:
        return UcasFeeData(
            fee_status="fee_parse_failed",
            fee_notes="Fees and funding section was not found.",
            parser_warnings=["Fees and funding section was not found."],
        )

    section_text = root.text()
    basis = _fee_basis(section_text)
    if NO_FEE_PROVIDED_RE.search(section_text):
        return UcasFeeData(
            fee_status="no_fee_provided",
            fee_basis=basis,
            fee_notes="UCAS states that fee information has not been provided.",
        )
    if OPTION_REQUIRED_RE.search(section_text):
        return UcasFeeData(
            fee_status="option_required",
            fee_basis=basis,
            fee_notes="A specific course option must be selected before fees are available.",
        )

    rows = _extract_fee_rows(root)
    concrete_rows = [
        row for row in rows if row.get("fee_amount") is not None
    ]
    international_rows = [
        row
        for row in concrete_rows
        if INTERNATIONAL_FEE_RE.search(row.get("label", ""))
    ]
    home_rows = [
        row
        for row in concrete_rows
        if HOME_FEE_RE.search(row.get("label", ""))
        and not INTERNATIONAL_FEE_RE.search(row.get("label", ""))
    ]

    international = international_rows[0] if international_rows else None
    home = home_rows[0] if home_rows else None
    result = UcasFeeData(
        international_fee_raw=(
            international.get("fee_raw", "") if international else ""
        ),
        international_fee_amount=(
            international.get("fee_amount") if international else None
        ),
        home_fee_raw=home.get("fee_raw", "") if home else "",
        home_fee_amount=home.get("fee_amount") if home else None,
        fee_basis=basis,
        raw_fee_rows=rows,
    )

    if len(concrete_rows) >= 2 and len(
        {row["fee_amount"] for row in concrete_rows}
    ) == 1:
        preferred = concrete_rows[0]
        result.preferred_fee_raw = preferred.get("fee_raw", "")
        result.preferred_fee_amount = preferred.get("fee_amount")
        result.preferred_fee_type = "same_across_listed_regions"
        result.fee_status = "same_across_listed_regions"
        return result

    if international:
        result.preferred_fee_raw = international.get("fee_raw", "")
        result.preferred_fee_amount = international.get("fee_amount")
        result.preferred_fee_type = _clean_text(
            international.get("label", "")
        ) or "international"
        result.fee_status = "international_fee_found"
        return result

    if home:
        result.preferred_fee_raw = home.get("fee_raw", "")
        result.preferred_fee_amount = home.get("fee_amount")
        result.preferred_fee_type = (
            f"home_fee_fallback:{_clean_text(home.get('label', ''))}"
            if _clean_text(home.get("label", ""))
            else "home_fee_fallback"
        )
        result.fee_status = "home_fee_fallback"
        result.fee_notes = (
            "No international-like fee row was listed; used the concrete "
            "home/UK fee as a non-inferred fallback."
        )
        return result

    if rows or _fee_table_or_labeled_fee_area_present(root):
        result.fee_status = "fee_table_present_no_amount"
        result.fee_notes = (
            "The Fees and funding section includes a fee table or labelled "
            "tuition-fee area, but no safe fee amount was supplied."
        )
        result.parser_warnings.append(result.fee_notes)
        return result

    result.fee_status = "fee_parse_failed"
    result.fee_notes = (
        "The Fees and funding section was fetched, but no supported fee "
        "status or safely classified fee row could be determined."
    )
    result.parser_warnings.append(result.fee_notes)
    return result


def _first_descendant_text(root: _HtmlNode, tag: str) -> str:
    for node in root.descendants(tag):
        value = node.text()
        if value:
            return value
    return ""


def _meta_content(root: _HtmlNode, *names: str) -> str:
    wanted = {name.lower() for name in names}
    for node in root.descendants("meta"):
        key = (
            node.attrs.get("property", "")
            or node.attrs.get("name", "")
            or node.attrs.get("itemprop", "")
        ).lower()
        if key in wanted:
            return _clean_text(node.attrs.get("content", ""))
    return ""


def _detail_key_values(root: _HtmlNode) -> dict[str, str]:
    values: dict[str, str] = {}

    definition_terms = list(root.descendants("dt"))
    definition_values = list(root.descendants("dd"))
    for term, value in zip(definition_terms, definition_values):
        key = _clean_text(term.text()).rstrip(":").lower()
        val = _clean_text(value.text())
        if key and val and key not in values:
            values[key] = val

    for tr in root.descendants("tr"):
        cells = [
            _clean_text(cell.text())
            for cell in tr.descendants()
            if cell.tag in {"td", "th"} and _clean_text(cell.text())
        ]
        if len(cells) >= 2:
            key = cells[0].rstrip(":").lower()
            val = cells[1]
            if key and val and key not in values:
                values[key] = val
    return values


def _value_for_labels(values: dict[str, str], *labels: str) -> str:
    wanted = [_clean_text(label).lower() for label in labels]
    for label in wanted:
        if label in values:
            return values[label]
    for key, value in values.items():
        if any(label in key or key in label for label in wanted):
            return value
    return ""


def _direct_detail_entry_requirements_text(html: str) -> str:
    source = str(html or "")
    match = re.search(r"Entry\s+requirements", source, flags=re.IGNORECASE)
    if not match:
        return ""
    start = match.start()
    stop_match = re.search(
        r"(?:Fees\s+(?:and|&amp;|&)\s+funding|Course\s+options|"
        r"How\s+to\s+apply|Course\s+contact|Provider\s+information|"
        r"Related\s+courses)",
        source[start + 1 :],
        flags=re.IGNORECASE,
    )
    end = len(source) if not stop_match else start + 1 + stop_match.start()
    fragment = _FragmentTreeParser()
    fragment.feed(source[start:end])
    return fragment.root.text()


def _detail_ucas_tariff(html: str, values: dict[str, str]) -> tuple[str, str]:
    entry_text = _direct_detail_entry_requirements_text(html)
    value = ""
    if entry_text:
        label_value = _value_for_labels(values, "UCAS Tariff")
        if label_value and label_value in entry_text:
            value = label_value
        if not value:
            match = re.search(
                r"UCAS\s+Tariff\s*:?\s*"
                r"((?:N/A)|(?:\d{1,3}\s*(?:-|â€“|â€”|to)\s*\d{1,3}"
                r"\s*(?:points?)?)|(?:\d{1,3}\s*(?:points?)?))",
                entry_text,
                flags=re.IGNORECASE,
            )
            if match:
                value = _clean_text(match.group(1))
    return (
        value,
        "detail_entry_requirements_ucas_tariff" if value else "",
    )


def parse_ucas_detail_page(html: str, url: str) -> UcasCourseRecord:
    """
    Parse a direct UCAS course detail page for single-course metadata.

    This is only for `/explore/courses/...` seeds. Listing/search rows remain
    sourced from listing cards, and detail pages are otherwise fee-only.
    """
    parser = _FragmentTreeParser()
    parser.feed(str(html or ""))
    root = parser.root
    values = _detail_key_values(root)
    title = (
        _first_descendant_text(root, "h1")
        or _meta_content(root, "og:title", "twitter:title")
        or _first_descendant_text(root, "title")
    )
    title = re.split(r"\s+\|\s+UCAS\b", title, maxsplit=1, flags=re.IGNORECASE)[0]
    title = re.sub(r"\s+-\s+UCAS\s*$", "", title, flags=re.IGNORECASE)

    provider = (
        _value_for_labels(values, "Provider", "University", "Institution")
        or _first_text_by_class(root, "provider")
        or _first_text_by_class(root, "institution")
    )
    tariff_raw, tariff_source = _detail_ucas_tariff(html, values)
    tariff_min, tariff_max = parse_ucas_tariff(tariff_raw)

    row = UcasCourseRecord(
        program_name=_clean_text(title),
        university_name=_clean_text(provider),
        program_url=normalize_ucas_course_url(url),
        detail_url=normalize_ucas_course_url(url),
        qualification=_value_for_labels(
            values,
            "Qualification",
            "Award",
            "Awarding qualification",
        ),
        duration=_value_for_labels(values, "Duration", "Course duration"),
        study_mode=_value_for_labels(
            values,
            "Study mode",
            "Mode of study",
            "Attendance",
        ),
        start_date_or_month=_value_for_labels(
            values,
            "Start date",
            "Start",
            "Start month",
        ),
        location=_value_for_labels(values, "Location", "Campus"),
        awarded_by=_value_for_labels(values, "Awarded by", "Awarding body"),
        ucas_tariff_raw=tariff_raw,
        ucas_tariff_min=tariff_min,
        ucas_tariff_max=tariff_max,
        ucas_tariff_source=tariff_source,
    )
    return row


class UcasFetchError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        security_detected: bool = False,
        security_reason: str = "",
        final_url: str = "",
        retryable: bool = True,
        retry_count: int = 0,
        backoff_applied_ms: int = 0,
        retry_after_seconds: Optional[float] = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.security_detected = security_detected
        self.security_reason = security_reason
        self.final_url = final_url
        self.retryable = retryable
        self.retry_count = retry_count
        self.backoff_applied_ms = backoff_applied_ms
        self.retry_after_seconds = retry_after_seconds


@dataclass
class UcasHttpDocument:
    html: str
    status_code: int
    final_url: str
    retry_count: int = 0
    backoff_applied_ms: int = 0
    retry_after_seconds: Optional[float] = None


@dataclass
class UcasSecuritySignal:
    detected: bool = False
    reason: str = ""


def detect_ucas_security_page(
    html: str = "",
    *,
    status_code: Optional[int] = None,
) -> UcasSecuritySignal:
    """
    Conservatively classify obvious UCAS/Cloudflare/security interstitials.

    This prevents challenge pages being treated as empty listings or normal
    fee pages. Plain HTTP 503 is still handled as a transient fetch failure
    unless security/challenge language is visible.
    """
    try:
        status = int(status_code) if status_code is not None else None
    except (TypeError, ValueError):
        status = None

    raw = str(html or "")
    text = _clean_text(re.sub(r"<[^>]+>", " ", raw))[:8000]
    challenge_match = UCAS_SECURITY_PAGE_RE.search(text)

    if status in {403, 429}:
        return UcasSecuritySignal(
            True,
            f"http_{status}_security_or_rate_limit",
        )
    if status == 503 and challenge_match:
        return UcasSecuritySignal(True, "http_503_security_challenge")
    if challenge_match:
        return UcasSecuritySignal(
            True,
            _clean_text(challenge_match.group(0)).lower().replace(" ", "_"),
        )
    return UcasSecuritySignal()


def _record_blocked_page(
    diagnostics: dict,
    *,
    page_type: str,
    url: str,
    reason: str,
) -> None:
    diagnostics["securityPageDetected"] = True
    diagnostics["blockedPageCount"] = int(
        diagnostics.get("blockedPageCount", 0) or 0
    ) + 1
    if page_type == "listing":
        diagnostics["blockedListingPageCount"] = int(
            diagnostics.get("blockedListingPageCount", 0) or 0
        ) + 1
        diagnostics["paginationBlocked"] = True
    elif page_type == "fee":
        diagnostics["blockedFeePageCount"] = int(
            diagnostics.get("blockedFeePageCount", 0) or 0
        ) + 1
    diagnostics.setdefault("blockedPageUrls", []).append(url)
    diagnostics.setdefault("blockedPageTypes", []).append(page_type)
    diagnostics.setdefault("blockedPageReasons", []).append(
        {
            "pageType": page_type,
            "url": url,
            "reason": reason,
        }
    )


def _record_rate_limit(
    diagnostics: dict,
    *,
    phase: str,
    url: str,
    exc: Optional[Exception] = None,
    request_stat: Optional[dict] = None,
) -> None:
    diagnostics["ucasRateLimited"] = True
    if not diagnostics.get("rateLimitFirstDetectedAtPhase"):
        diagnostics["rateLimitFirstDetectedAtPhase"] = phase
        diagnostics["rateLimitFirstUrl"] = url
        diagnostics["rateLimitHttpStatus"] = getattr(exc, "status_code", None)
        diagnostics["rateLimitRetryAfter"] = getattr(
            exc,
            "retry_after_seconds",
            None,
        )
    diagnostics["consecutiveRateLimitCount"] = int(
        diagnostics.get("consecutiveRateLimitCount", 0) or 0
    ) + 1
    diagnostics["rateLimitBackoffApplied"] = bool(
        diagnostics.get("rateLimitBackoffApplied", False)
        or getattr(exc, "backoff_applied_ms", 0)
        or (request_stat or {}).get("backoffApplied")
    )


def _reset_rate_limit_streak(diagnostics: dict) -> None:
    diagnostics["consecutiveRateLimitCount"] = 0


def _prefer_context_url(final_url: str, requested_url: str) -> str:
    """
    Prefer the actual final URL, but keep the requested listing/detail URL
    when a test double or unusual response reports only the UCAS origin.
    """
    final = str(final_url or "").strip()
    requested = str(requested_url or "").strip()
    try:
        final_path = urlparse(final).path or "/"
        requested_path = urlparse(requested).path or "/"
    except Exception:
        return final or requested
    if final and final_path != "/":
        return final
    if requested and requested_path != "/":
        return requested
    return final or requested


def _new_fee_page_stat(
    row: UcasCourseRecord,
    *,
    fetch_attempted: bool = True,
) -> dict:
    return {
        "programmeName": row.program_name,
        "detailUrl": row.detail_url or row.program_url,
        "fetchAttempted": fetch_attempted,
        "fetchStatus": "attempted" if fetch_attempted else "not_attempted",
        "httpStatus": None,
        "finalUrl": "",
        "securityPageDetected": False,
        "securityReason": "",
        "feeSectionFound": False,
        "parsedFeeStatus": "",
        "retryCount": 0,
        "attemptCount": 0,
        "backoffApplied": False,
        "backoffAppliedMs": 0,
        "retryAfter": None,
        "configuredDelayMs": 0,
        "delayApplied": False,
        "parserWarnings": [],
        "parserErrors": [],
    }


def _append_fee_page_stat(diagnostics: dict, stat: dict) -> None:
    diagnostics.setdefault("feePageStats", []).append(stat)
    diagnostics.setdefault("feePageDiagnostics", []).append(stat)


def _ucas_fee_section_found(html: str) -> bool:
    return _fee_section_root(html) is not None


def _mark_fee_skipped(
    row: UcasCourseRecord,
    diagnostics: dict,
    *,
    status: str,
    reason: str,
) -> None:
    row.fee_fetch_status = "skipped"
    row.fee = UcasFeeData(
        fee_status=status,
        fee_notes=reason,
        parser_warnings=[reason],
    )
    stat = _new_fee_page_stat(row, fetch_attempted=False)
    stat["fetchStatus"] = status
    stat["parsedFeeStatus"] = status
    stat["parserWarnings"].append(reason)
    _append_fee_page_stat(diagnostics, stat)


def _ucas_request_headers(referer: str = "") -> dict[str, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8"
        ),
        "Accept-Language": "en-GB,en;q=0.9",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
    }
    if referer:
        headers["Referer"] = referer
    return headers


def _retry_after_seconds(headers: object) -> Optional[float]:
    value = ""
    try:
        value = str(headers.get("Retry-After", "") or "")
    except Exception:
        value = ""
    value = value.strip()
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, (parsed - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return None


def _jitter_ms() -> int:
    jitter = max(0, int(UCAS_JITTER_MS))
    return random.randint(0, jitter) if jitter else 0


def _backoff_delay_ms(
    *,
    attempt: int,
    retry_after_seconds: Optional[float],
) -> int:
    retry_after_ms = (
        int(float(retry_after_seconds) * 1000)
        if retry_after_seconds is not None
        else 0
    )
    exponential_ms = int(UCAS_BACKOFF_BASE_MS) * (2 ** max(0, attempt))
    return min(
        max(int(UCAS_BACKOFF_MAX_MS), 0),
        max(retry_after_ms, exponential_ms) + _jitter_ms(),
    )


async def _maybe_ucas_sleep(delay_ms: int, *, enabled: bool) -> None:
    if enabled and delay_ms > 0:
        await asyncio.sleep(delay_ms / 1000)


def _mark_request_retry(
    request_stat: Optional[dict],
    *,
    delay_ms: int,
    retry_after_seconds: Optional[float],
) -> None:
    if request_stat is None:
        return
    request_stat["retryCount"] = int(request_stat.get("retryCount", 0) or 0) + 1
    request_stat["backoffApplied"] = True
    request_stat["backoffAppliedMs"] = int(
        request_stat.get("backoffAppliedMs", 0) or 0
    ) + int(delay_ms)
    if retry_after_seconds is not None:
        request_stat["retryAfter"] = retry_after_seconds


async def fetch_ucas_document(
    client: httpx.AsyncClient,
    url: str,
    *,
    retries: int = UCAS_HTTP_RETRIES,
    referer: str = "",
    phase_delay_ms: int = UCAS_BASE_DELAY_MS,
    enable_delays: bool = True,
    request_stat: Optional[dict] = None,
) -> UcasHttpDocument:
    last_error: Optional[Exception] = None
    retry_count = 0
    backoff_applied_ms = 0
    retry_after_seen: Optional[float] = None
    attempts = max(1, int(retries) + 1)
    for attempt in range(attempts):
        try:
            if request_stat is not None:
                request_stat["attemptCount"] = attempt + 1
            if attempt == 0:
                if request_stat is not None:
                    request_stat["configuredDelayMs"] = int(phase_delay_ms)
                    request_stat["delayApplied"] = bool(
                        enable_delays and int(phase_delay_ms) > 0
                    )
                await _maybe_ucas_sleep(
                    int(phase_delay_ms) + _jitter_ms(),
                    enabled=enable_delays and int(phase_delay_ms) > 0,
                )
            response = await client.get(
                url,
                headers=_ucas_request_headers(referer),
            )
            final_url = str(getattr(response, "url", "") or url)
            security_signal = detect_ucas_security_page(
                response.text,
                status_code=response.status_code,
            )
            if security_signal.detected:
                retry_after = _retry_after_seconds(
                    getattr(response, "headers", {}) or {}
                )
                error = UcasFetchError(
                    "UCAS security/block page detected: "
                    f"{security_signal.reason}.",
                    status_code=int(response.status_code),
                    security_detected=True,
                    security_reason=security_signal.reason,
                    final_url=final_url,
                    retryable=True,
                    retry_count=retry_count,
                    backoff_applied_ms=backoff_applied_ms,
                    retry_after_seconds=retry_after,
                )
                last_error = error
                if attempt + 1 >= attempts:
                    break
                delay_ms = _backoff_delay_ms(
                    attempt=attempt,
                    retry_after_seconds=retry_after,
                )
                retry_count += 1
                backoff_applied_ms += delay_ms
                retry_after_seen = retry_after_seen or retry_after
                _mark_request_retry(
                    request_stat,
                    delay_ms=delay_ms,
                    retry_after_seconds=retry_after,
                )
                await _maybe_ucas_sleep(delay_ms, enabled=enable_delays)
                continue
            if response.status_code in {429, 500, 502, 503, 504}:
                retry_after = _retry_after_seconds(
                    getattr(response, "headers", {}) or {}
                )
                error = UcasFetchError(
                    f"UCAS returned retryable HTTP {response.status_code}.",
                    status_code=int(response.status_code),
                    final_url=final_url,
                    retryable=True,
                    retry_count=retry_count,
                    backoff_applied_ms=backoff_applied_ms,
                    retry_after_seconds=retry_after,
                )
                last_error = error
                if attempt + 1 >= attempts:
                    break
                delay_ms = _backoff_delay_ms(
                    attempt=attempt,
                    retry_after_seconds=retry_after,
                )
                retry_count += 1
                backoff_applied_ms += delay_ms
                retry_after_seen = retry_after_seen or retry_after
                _mark_request_retry(
                    request_stat,
                    delay_ms=delay_ms,
                    retry_after_seconds=retry_after,
                )
                await _maybe_ucas_sleep(delay_ms, enabled=enable_delays)
                continue
            response.raise_for_status()
            return UcasHttpDocument(
                html=response.text,
                status_code=int(response.status_code),
                final_url=final_url,
                retry_count=retry_count,
                backoff_applied_ms=backoff_applied_ms,
                retry_after_seconds=retry_after_seen,
            )
        except (httpx.HTTPError, UcasFetchError) as exc:
            last_error = exc
            if attempt + 1 >= attempts:
                break
            retry_after = getattr(exc, "retry_after_seconds", None)
            delay_ms = _backoff_delay_ms(
                attempt=attempt,
                retry_after_seconds=retry_after,
            )
            retry_count += 1
            backoff_applied_ms += delay_ms
            retry_after_seen = retry_after_seen or retry_after
            _mark_request_retry(
                request_stat,
                delay_ms=delay_ms,
                retry_after_seconds=retry_after,
            )
            await _maybe_ucas_sleep(delay_ms, enabled=enable_delays)
    status_code = getattr(last_error, "status_code", None)
    if status_code is None:
        response = getattr(last_error, "response", None)
        status_code = getattr(response, "status_code", None)
    raise UcasFetchError(
        str(last_error or "UCAS static fetch failed."),
        status_code=status_code,
        security_detected=bool(
            getattr(last_error, "security_detected", False)
        ),
        security_reason=str(getattr(last_error, "security_reason", "") or ""),
        final_url=str(getattr(last_error, "final_url", "") or ""),
        retryable=bool(getattr(last_error, "retryable", True)),
        retry_count=retry_count,
        backoff_applied_ms=backoff_applied_ms,
        retry_after_seconds=retry_after_seen
        or getattr(last_error, "retry_after_seconds", None),
    )


async def fetch_ucas_html(
    client: httpx.AsyncClient,
    url: str,
    *,
    retries: int = UCAS_HTTP_RETRIES,
    referer: str = "",
    phase_delay_ms: int = UCAS_BASE_DELAY_MS,
    enable_delays: bool = True,
) -> str:
    """Compatibility helper returning only the static response HTML."""
    return (
        await fetch_ucas_document(
            client,
            url,
            retries=retries,
            referer=referer,
            phase_delay_ms=phase_delay_ms,
            enable_delays=enable_delays,
        )
    ).html


@dataclass
class UcasExtractionResult:
    rows: list[UcasCourseRecord]
    diagnostics: dict
    warnings: list[str]
    partial: bool = False


def _base_diagnostics(seed_url: str, seed_type: str) -> dict:
    return {
        "ucasMode": True,
        "ucasDetected": True,
        "ucasSeedType": seed_type,
        "seedUrl": seed_url,
        "normalizedSeedUrl": seed_url,
        "providerSearchUrl": seed_url,
        "staticOnly": True,
        "llmUsed": False,
        "playwrightUsed": False,
        "ucasComplete": False,
        "ucasValidationStatus": "incomplete",
        "expectedResultCount": None,
        "expectedResultCountSource": "",
        "expectedCountConfidence": "unknown",
        "listingPagesExpected": None,
        "listingPagesAttempted": 0,
        "listingPagesFetched": 0,
        "listingPagesParsed": 0,
        "listingPageUrls": [],
        "listingPageStats": [],
        "listingPageNumbersAttempted": [],
        "listingPageDiagnostics": [],
        "listingCardsSeen": 0,
        "listingCardsParsed": 0,
        "listingCardsWithoutRows": 0,
        "listingRowsFound": 0,
        "rowsOutput": 0,
        "uniqueCourseUrls": 0,
        "uniqueCourses": 0,
        "duplicateRowsSkipped": 0,
        "rowsExcludedByCap": 0,
        "missingProgramNameCount": 0,
        "missingProgramUrlCount": 0,
        "missingTariffRawCount": 0,
        "detailFeePagesAttempted": 0,
        "detailFeePagesFetched": 0,
        "detailFeePagesSucceeded": 0,
        "feeDetailsAttempted": 0,
        "feeDetailsFetched": 0,
        "feeDetailsSucceeded": 0,
        "feePageStats": [],
        "feePageDiagnostics": [],
        "feeFoundCount": 0,
        "feesFound": 0,
        "sameAcrossListedRegionsCount": 0,
        "internationalFeeFoundCount": 0,
        "internationalFeesFound": 0,
        "homeFeeFallbackCount": 0,
        "fallbackFeesUsed": 0,
        "noFeeProvidedCount": 0,
        "optionRequiredCount": 0,
        "feeFetchFailedCount": 0,
        "feeFetchFailureCount": 0,
        "feeParseFailedCount": 0,
        "feeFetchSkippedDueToRateLimitCount": 0,
        "feeFetchSkippedDueToListingBlockCount": 0,
        "paginationCapped": False,
        "paginationBlocked": False,
        "paginationComplete": False,
        "paginationTraversalComplete": False,
        "parsedCurrentPage": None,
        "parsedTotalPages": None,
        "paginationStoppedReason": "",
        "securityPageDetected": False,
        "blockedPageCount": 0,
        "blockedListingPageCount": 0,
        "blockedFeePageCount": 0,
        "blockedPageUrls": [],
        "blockedPageTypes": [],
        "blockedPageReasons": [],
        "ucasRateLimited": False,
        "rateLimitFirstDetectedAtPhase": None,
        "rateLimitFirstUrl": "",
        "rateLimitHttpStatus": None,
        "rateLimitRetryAfter": None,
        "consecutiveRateLimitCount": 0,
        "rateLimitBackoffApplied": False,
        "rateLimitStoppedPhase": "",
        "feePhaseStoppedReason": "",
        "feeFetchSkippedDueToRateLimitUrls": [],
        "validationErrors": [],
        "validationWarnings": [],
        "errors": [],
        "warnings": [],
    }


def _update_fee_diagnostics(diagnostics: dict, rows: list[UcasCourseRecord]):
    fee_found_count = sum(
        1 for row in rows if row.fee.preferred_fee_raw
    )
    diagnostics["feeFoundCount"] = fee_found_count
    diagnostics["feesFound"] = fee_found_count
    diagnostics["sameAcrossListedRegionsCount"] = sum(
        1
        for row in rows
        if row.fee.fee_status == "same_across_listed_regions"
    )
    international_count = sum(
        1
        for row in rows
        if row.fee.fee_status == "international_fee_found"
        or bool(row.fee.international_fee_raw)
    )
    diagnostics["internationalFeeFoundCount"] = international_count
    diagnostics["internationalFeesFound"] = international_count
    home_fallback_count = sum(
        1 for row in rows if row.fee.fee_status == "home_fee_fallback"
    )
    diagnostics["homeFeeFallbackCount"] = home_fallback_count
    diagnostics["fallbackFeesUsed"] = home_fallback_count
    diagnostics["noFeeProvidedCount"] = sum(
        1 for row in rows if row.fee.fee_status == "no_fee_provided"
    )
    diagnostics["optionRequiredCount"] = sum(
        1 for row in rows if row.fee.fee_status == "option_required"
    )
    fee_fetch_failed_count = sum(
        1 for row in rows if row.fee.fee_status == "fee_fetch_failed"
    )
    diagnostics["feeFetchFailedCount"] = fee_fetch_failed_count
    diagnostics["feeFetchFailureCount"] = fee_fetch_failed_count
    diagnostics["feeParseFailedCount"] = sum(
        1 for row in rows if row.fee.fee_status == "fee_parse_failed"
    )
    diagnostics["feeFetchSkippedDueToRateLimitCount"] = sum(
        1
        for row in rows
        if row.fee.fee_status == "fee_not_attempted_due_to_rate_limit"
    )
    diagnostics["feeFetchSkippedDueToListingBlockCount"] = sum(
        1
        for row in rows
        if row.fee.fee_status == "fee_not_attempted_due_to_listing_block"
    )
    diagnostics["feeDetailsAttempted"] = int(
        diagnostics.get("detailFeePagesAttempted", 0) or 0
    )
    diagnostics["feeDetailsFetched"] = int(
        diagnostics.get("detailFeePagesFetched", 0) or 0
    )
    fee_details_succeeded = sum(
        1
        for row in rows
        if row.fee.fee_status in UCAS_NON_FAILURE_FEE_STATUSES
    )
    diagnostics["feeDetailsSucceeded"] = fee_details_succeeded
    diagnostics["detailFeePagesSucceeded"] = fee_details_succeeded


def validate_ucas_completeness(
    rows: list[UcasCourseRecord],
    diagnostics: dict,
) -> dict:
    """
    Validate that a UCAS run reconciles counts, rows, fees, and pagination.

    Useful rows are always retained. This validator only decides whether the
    connector may truthfully describe the run as complete.
    """
    validation_errors: list[str] = []
    validation_warnings: list[str] = []
    seed_type = diagnostics.get("ucasSeedType", "listing")

    missing_program_name = 0
    missing_program_url = 0
    missing_tariff_raw = 0
    for index, row in enumerate(rows, start=1):
        row.validation_errors.clear()
        row.validation_warnings.clear()
        if not _clean_text(row.program_name):
            missing_program_name += 1
            row.validation_errors.append("missing_program_name")
        if not _clean_text(row.program_url):
            missing_program_url += 1
            row.validation_errors.append("missing_program_url")
        if row.ucas_tariff_raw == "":
            missing_tariff_raw += 1
            if seed_type == "listing":
                row.validation_errors.append("missing_ucas_tariff_raw")
            else:
                row.validation_warnings.append("missing_ucas_tariff_raw")
        if not _clean_text(row.fee.fee_status):
            row.validation_errors.append("missing_fee_status")
        elif row.fee.fee_status in UCAS_FEE_FAILURE_STATUSES:
            row.validation_errors.append(row.fee.fee_status)
        elif row.fee.fee_status not in UCAS_NON_FAILURE_FEE_STATUSES:
            row.validation_errors.append(
                f"unsupported_fee_status:{row.fee.fee_status}"
            )

        if seed_type == "listing":
            for field_name in UCAS_EXPECTED_LISTING_FIELDS:
                if not _clean_text(getattr(row, field_name, "")):
                    row.validation_warnings.append(
                        f"missing_expected_listing_field:{field_name}"
                    )
        if row.validation_errors:
            validation_errors.append(
                f"Row {index} ({row.program_url or 'missing URL'}): "
                + ", ".join(row.validation_errors)
            )
        if row.validation_warnings:
            validation_warnings.append(
                f"Row {index} ({row.program_url or 'missing URL'}): "
                + ", ".join(row.validation_warnings)
            )

    rows_output = len(rows)
    unique_urls = len(
        {
            normalize_ucas_course_url(row.program_url)
            for row in rows
            if row.program_url
        }
    )
    diagnostics["rowsOutput"] = rows_output
    diagnostics["uniqueCourseUrls"] = unique_urls
    diagnostics["uniqueCourses"] = unique_urls
    diagnostics["missingProgramNameCount"] = missing_program_name
    diagnostics["missingProgramUrlCount"] = missing_program_url
    diagnostics["missingTariffRawCount"] = missing_tariff_raw

    expected_count = diagnostics.get("expectedResultCount")
    count_mismatch = (
        seed_type == "listing"
        and expected_count is not None
        and rows_output != expected_count
    )
    if count_mismatch:
        validation_errors.append(
            f"Expected {expected_count} UCAS result row(s), but output "
            f"{rows_output} unique row(s)."
        )

    cards_without_rows = int(
        diagnostics.get("listingCardsWithoutRows", 0) or 0
    )
    if cards_without_rows:
        validation_errors.append(
            f"{cards_without_rows} UCAS listing card(s) did not produce rows."
        )

    cards_parsed = int(diagnostics.get("listingCardsParsed", 0) or 0)
    duplicate_rows = int(diagnostics.get("duplicateRowsSkipped", 0) or 0)
    rows_excluded_by_cap = int(diagnostics.get("rowsExcludedByCap", 0) or 0)
    if duplicate_rows:
        validation_warnings.append(
            f"{duplicate_rows} repeated UCAS course URL row(s) were skipped."
        )
    if (
        seed_type == "listing"
        and cards_parsed
        != rows_output + duplicate_rows + rows_excluded_by_cap
    ):
        validation_errors.append(
            "Parsed listing card accounting did not reconcile with output, "
            "duplicates, and cap exclusions."
        )

    fee_attempted = int(diagnostics.get("feeDetailsAttempted", 0) or 0)
    if fee_attempted != rows_output:
        validation_errors.append(
            f"Fee details were attempted for {fee_attempted} of "
            f"{rows_output} output row(s)."
        )

    fee_failures = (
        int(diagnostics.get("feeFetchFailedCount", 0) or 0)
        + int(diagnostics.get("feeParseFailedCount", 0) or 0)
    )
    fee_skipped = (
        int(diagnostics.get("feeFetchSkippedDueToRateLimitCount", 0) or 0)
        + int(
            diagnostics.get("feeFetchSkippedDueToListingBlockCount", 0) or 0
        )
    )
    fee_succeeded = int(diagnostics.get("feeDetailsSucceeded", 0) or 0)
    if fee_succeeded + fee_failures + fee_skipped != rows_output:
        validation_errors.append(
            "Fee outcome accounting did not reconcile with output rows."
        )
    if fee_failures:
        validation_errors.append(
            f"{fee_failures} row(s) had fee fetch or parse failures."
        )
    if fee_skipped:
        validation_errors.append(
            f"{fee_skipped} row(s) had UCAS fee detail fetch skipped due "
            "to rate-limit safety."
        )

    pagination_reason = diagnostics.get("paginationStoppedReason", "")
    capped = pagination_reason in {
        "max_page_cap_reached",
        "max_course_cap_reached",
    }
    diagnostics["paginationCapped"] = capped
    if capped:
        validation_errors.append(
            f"UCAS pagination was capped: {pagination_reason}."
        )

    if pagination_reason in {
        "repeated_fetch_failures",
        "page_url_repeated",
        "course_urls_repeated",
        "repeated_full_page_course_url_set",
        "premature_empty_page",
        "no_valid_course_rows",
        "expected_count_exceeded",
        "not_course_listing_url",
        "security_page_detected",
        "direct_detail_security_page_detected",
    }:
        validation_errors.append(
            f"UCAS pagination stopped incompletely: {pagination_reason}."
        )

    if diagnostics.get("securityPageDetected"):
        validation_errors.append(
            "UCAS security/block page(s) were detected: "
            + ", ".join(
                str(item)
                for item in diagnostics.get("blockedPageUrls", []) or []
            )
        )

    parsed_total_pages = diagnostics.get("parsedTotalPages")
    fetched_page_numbers = {
        int(stat.get("pageNumber"))
        for stat in diagnostics.get("listingPageStats", [])
        if stat.get("fetchStatus") == "fetched"
        and str(stat.get("pageNumber", "")).isdigit()
    }
    if parsed_total_pages is not None:
        expected_page_numbers = set(
            range(1, int(parsed_total_pages) + 1)
        )
        missing_fetched_pages = sorted(
            expected_page_numbers - fetched_page_numbers
        )
        if missing_fetched_pages:
            validation_errors.append(
                "UCAS exposed a total page count, but these page(s) were "
                "not fetched successfully: "
                + ", ".join(str(value) for value in missing_fetched_pages)
                + "."
            )
        diagnostics["paginationTraversalComplete"] = not missing_fetched_pages
        diagnostics["listingPagesExpected"] = int(parsed_total_pages)

    for error in diagnostics.get("errors", []) or []:
        if error not in validation_errors:
            validation_errors.append(str(error))

    reliable_pagination = bool(
        diagnostics.get("paginationTraversalComplete", False)
    )
    expected_count_known = expected_count is not None
    if (
        seed_type == "listing"
        and not expected_count_known
        and not reliable_pagination
    ):
        validation_warnings.append(
            "UCAS did not expose a reliable exact result count or a fully "
            "traversed last-page signal."
        )

    missing_required = bool(
        missing_program_name
        or missing_program_url
        or (seed_type == "listing" and missing_tariff_raw)
        or any(
            "missing_fee_status" in row.validation_errors
            for row in rows
        )
        or cards_without_rows
    )

    if count_mismatch:
        validation_status = "count_mismatch"
    elif missing_required:
        validation_status = "missing_required_fields"
    elif fee_failures:
        validation_status = "fee_failures"
    elif validation_errors:
        validation_status = "incomplete"
    elif (
        seed_type == "listing"
        and not expected_count_known
        and not reliable_pagination
    ):
        validation_status = "unknown_expected_count"
    else:
        validation_status = "complete"

    ucas_complete = validation_status == "complete"
    diagnostics["paginationComplete"] = bool(
        diagnostics.get("paginationTraversalComplete", False)
        or pagination_reason in {
            "expected_count_reached",
            "expected_zero_results",
        }
    )
    diagnostics["ucasComplete"] = ucas_complete
    diagnostics["ucasValidationStatus"] = validation_status
    diagnostics["validationErrors"] = validation_errors
    diagnostics["validationWarnings"] = validation_warnings
    diagnostics["partial"] = not ucas_complete
    return diagnostics


def _finalize_ucas_result(
    rows: list[UcasCourseRecord],
    diagnostics: dict,
    warnings: list[str],
) -> UcasExtractionResult:
    _update_fee_diagnostics(diagnostics, rows)
    validate_ucas_completeness(rows, diagnostics)
    if not diagnostics["ucasComplete"]:
        summary = (
            "UCAS completeness validation marked this run incomplete: "
            f"{diagnostics['ucasValidationStatus']}."
        )
        if summary not in warnings:
            warnings.append(summary)
    diagnostics["warnings"] = list(warnings)
    return UcasExtractionResult(
        rows=rows,
        diagnostics=diagnostics,
        warnings=warnings,
        partial=not diagnostics["ucasComplete"],
    )


async def extract_ucas(
    seed_url: str,
    *,
    client: Optional[httpx.AsyncClient] = None,
    max_pages: int = UCAS_MAX_PAGES,
    max_courses: int = UCAS_MAX_COURSES,
    max_consecutive_failures: int = UCAS_MAX_CONSECUTIVE_FAILURES,
    detail_concurrency: int = UCAS_DETAIL_CONCURRENCY,
) -> UcasExtractionResult:
    """
    Run the isolated UCAS static listing + fee-only detail connector.

    The optional client supports deterministic unit tests without live network.
    """
    seed_type = ucas_seed_type(seed_url)
    if seed_type is None:
        raise ValueError("URL is not a supported UCAS URL.")

    diagnostics = _base_diagnostics(seed_url, seed_type)
    warnings: list[str] = []
    if seed_type == "listing":
        diagnostics["normalizedSeedUrl"] = (
            normalize_ucas_listing_seed_url(seed_url)
        )
        diagnostics["requestedSeedPage"] = initial_ucas_page(seed_url)
    elif seed_type == "provider_search":
        diagnostics["paginationStoppedReason"] = (
            "not_course_listing_url"
        )
        message = (
            "This UCAS URL is a provider-directory/search page, not a "
            "course-results listing URL."
        )
        diagnostics["errors"].append(message)
        warnings.append(message)
        return _finalize_ucas_result([], diagnostics, warnings)
    owns_client = client is None
    if client is None:
        timeout = httpx.Timeout(
            UCAS_HTTP_TIMEOUT_SECONDS,
            connect=min(UCAS_HTTP_TIMEOUT_SECONDS, 10.0),
        )
        client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={
                **_ucas_request_headers(),
            },
        )
    polite_delays_enabled = owns_client

    try:
        if seed_type == "detail":
            diagnostics["detailFeePagesAttempted"] = 1
            row = UcasCourseRecord(
                program_url=normalize_ucas_course_url(seed_url),
                detail_url=normalize_ucas_course_url(seed_url),
            )
            fee_stat = _new_fee_page_stat(row)
            _append_fee_page_stat(diagnostics, fee_stat)
            try:
                detail_document = await fetch_ucas_document(
                    client,
                    seed_url,
                    referer="https://www.ucas.com/",
                    phase_delay_ms=UCAS_DETAIL_DELAY_MS,
                    enable_delays=polite_delays_enabled,
                    request_stat=fee_stat,
                )
                detail_html = detail_document.html
                detail_context_url = _prefer_context_url(
                    detail_document.final_url,
                    seed_url,
                )
                parsed_detail_row = parse_ucas_detail_page(
                    detail_html,
                    detail_context_url,
                )
                parsed_detail_row.fee = row.fee
                row = parsed_detail_row
                fee_stat["programmeName"] = row.program_name
                fee_stat["detailUrl"] = row.detail_url or row.program_url
                diagnostics["directDetailParserRan"] = True
                diagnostics["directDetailProgramNameFound"] = bool(
                    row.program_name
                )
                diagnostics["directDetailProviderFound"] = bool(
                    row.university_name
                )
                diagnostics["directDetailTariffFound"] = bool(
                    row.ucas_tariff_raw
                )
                diagnostics["detailFeePagesFetched"] = 1
                row.fee_fetch_status = "fetched"
                fee_stat["fetchStatus"] = "fetched"
                fee_stat["httpStatus"] = detail_document.status_code
                fee_stat["finalUrl"] = detail_document.final_url
                fee_stat["retryCount"] = detail_document.retry_count
                fee_stat["backoffAppliedMs"] = (
                    detail_document.backoff_applied_ms
                )
                fee_stat["backoffApplied"] = bool(
                    detail_document.backoff_applied_ms
                )
                fee_stat["retryAfter"] = detail_document.retry_after_seconds
                fee_stat["feeSectionFound"] = _ucas_fee_section_found(
                    detail_html
                )
                try:
                    row.fee = parse_ucas_fee_page(detail_html)
                    fee_stat["parsedFeeStatus"] = row.fee.fee_status
                    fee_stat["parserWarnings"] = list(
                        row.fee.parser_warnings
                    )
                    if row.fee.fee_status == "fee_parse_failed":
                        fee_stat["parserErrors"].append(
                            row.fee.fee_notes
                            or "UCAS fee parser could not classify the fee state."
                        )
                except Exception as exc:
                    row.fee = UcasFeeData(
                        fee_status="fee_parse_failed",
                        fee_notes=str(exc)[:300],
                        parser_warnings=[
                            f"Unexpected UCAS fee parser failure: {str(exc)[:300]}"
                        ],
                    )
                    fee_stat["parsedFeeStatus"] = "fee_parse_failed"
                    fee_stat["parserErrors"].append(str(exc)[:300])
            except Exception as exc:
                security_detected = bool(
                    getattr(exc, "security_detected", False)
                )
                security_reason = str(
                    getattr(exc, "security_reason", "") or ""
                )
                row.fee_fetch_status = "failed"
                row.fee = UcasFeeData(
                    fee_status="fee_fetch_failed",
                    fee_notes=str(exc)[:300],
                )
                fee_stat["fetchStatus"] = (
                    "blocked" if security_detected else "failed"
                )
                fee_stat["httpStatus"] = getattr(exc, "status_code", None)
                fee_stat["finalUrl"] = str(
                    getattr(exc, "final_url", "") or ""
                )
                fee_stat["securityPageDetected"] = security_detected
                fee_stat["securityReason"] = security_reason
                fee_stat["parsedFeeStatus"] = "fee_fetch_failed"
                fee_stat["parserErrors"].append(str(exc)[:300])
                if security_detected:
                    _record_blocked_page(
                        diagnostics,
                        page_type="fee",
                        url=seed_url,
                        reason=security_reason or str(exc)[:120],
                    )
                    _record_rate_limit(
                        diagnostics,
                        phase="fee",
                        url=seed_url,
                        exc=exc,
                        request_stat=fee_stat,
                    )
                    diagnostics["paginationStoppedReason"] = (
                        "direct_detail_security_page_detected"
                    )
                    diagnostics["feePhaseStoppedReason"] = (
                        "direct_detail_rate_limited"
                    )
                diagnostics["errors"].append(
                    f"UCAS detail fee fetch failed: {str(exc)[:300]}"
                )
            diagnostics["uniqueCourses"] = 1
            if not diagnostics["paginationStoppedReason"]:
                diagnostics["paginationStoppedReason"] = "direct_detail"
            rows = [row]
            return _finalize_ucas_result(rows, diagnostics, warnings)

        all_rows: list[UcasCourseRecord] = []
        seen_page_urls: set[str] = set()
        seen_course_urls: set[str] = set()
        normalized_seed_url = diagnostics["normalizedSeedUrl"]
        page_number = 1
        initial_page_number = page_number
        diagnostics["initialPageNumber"] = initial_page_number
        consecutive_failures = 0
        last_page_signal: Optional[int] = None
        fetched_page_numbers: list[int] = []
        discovered_page_urls: dict[int, str] = {
            1: normalized_seed_url,
        }
        seen_full_page_course_sets: dict[frozenset[str], int] = {}
        page_limit = max(1, int(max_pages))
        course_limit = max(1, int(max_courses))
        previous_listing_url = ""

        while diagnostics["listingPagesAttempted"] < page_limit:
            if len(all_rows) >= course_limit:
                diagnostics["paginationStoppedReason"] = "max_course_cap_reached"
                break
            page_url = discovered_page_urls.get(
                page_number,
                build_ucas_page_url(normalized_seed_url, page_number),
            )
            normalized_page_url = page_url.lower()
            if normalized_page_url in seen_page_urls:
                diagnostics["listingPagesAttempted"] += 1
                diagnostics["listingPageNumbersAttempted"].append(
                    page_number
                )
                diagnostics["listingPageUrls"].append(page_url)
                repeated_page_stat = {
                    "pageNumber": page_number,
                    "pageUrl": page_url,
                    "fetchAttempted": False,
                    "fetchStatus": "repeated",
                    "httpStatus": None,
                    "finalUrl": "",
                    "securityPageDetected": False,
                    "securityReason": "",
                    "retryCount": 0,
                    "attemptCount": 0,
                    "backoffApplied": False,
                    "backoffAppliedMs": 0,
                    "retryAfter": None,
                    "configuredDelayMs": 0,
                    "delayApplied": False,
                    "cardsSeen": 0,
                    "cardsParsed": 0,
                    "uniqueCourseUrlsParsed": 0,
                    "duplicateCourseUrls": 0,
                    "parserWarnings": [],
                    "parserErrors": [
                        "Repeated normalized listing page URL detected."
                    ],
                }
                diagnostics["listingPageDiagnostics"].append(
                    repeated_page_stat
                )
                diagnostics["listingPageStats"].append(
                    repeated_page_stat
                )
                diagnostics["paginationStoppedReason"] = "page_url_repeated"
                break
            seen_page_urls.add(normalized_page_url)
            diagnostics["listingPageNumbersAttempted"].append(page_number)
            diagnostics["listingPagesAttempted"] += 1
            diagnostics["listingPageUrls"].append(page_url)
            page_diagnostic = {
                "pageNumber": page_number,
                "pageUrl": page_url,
                "fetchAttempted": True,
                "fetchStatus": "attempted",
                "httpStatus": None,
                "finalUrl": "",
                "securityPageDetected": False,
                "securityReason": "",
                "retryCount": 0,
                "attemptCount": 0,
                "backoffApplied": False,
                "backoffAppliedMs": 0,
                "retryAfter": None,
                "configuredDelayMs": 0,
                "delayApplied": False,
                "cardsSeen": 0,
                "cardsParsed": 0,
                "uniqueCourseUrlsParsed": 0,
                "cardsWithoutRows": 0,
                "newUniqueRows": 0,
                "duplicateCourseUrls": 0,
                "rowsExcludedByCap": 0,
                "expectedResultCount": None,
                "parsedCurrentPage": None,
                "lastPage": None,
                "paginationPageNumbers": [],
                "nextPageNumber": None,
                "paginationSignalSource": "",
                "parserWarnings": [],
                "parserErrors": [],
            }
            diagnostics["listingPageDiagnostics"].append(page_diagnostic)
            diagnostics["listingPageStats"].append(page_diagnostic)

            try:
                listing_document = await fetch_ucas_document(
                    client,
                    page_url,
                    referer=previous_listing_url or "https://www.ucas.com/",
                    phase_delay_ms=(
                        0 if page_number == 1 else UCAS_LISTING_DELAY_MS
                    ),
                    enable_delays=polite_delays_enabled,
                    request_stat=page_diagnostic,
                )
                listing_html = listing_document.html
                consecutive_failures = 0
                _reset_rate_limit_streak(diagnostics)
                page_diagnostic["fetchStatus"] = "fetched"
                page_diagnostic["httpStatus"] = (
                    listing_document.status_code
                )
                page_diagnostic["finalUrl"] = listing_document.final_url
                page_diagnostic["retryCount"] = listing_document.retry_count
                page_diagnostic["backoffAppliedMs"] = (
                    listing_document.backoff_applied_ms
                )
                page_diagnostic["backoffApplied"] = bool(
                    listing_document.backoff_applied_ms
                )
                page_diagnostic["retryAfter"] = (
                    listing_document.retry_after_seconds
                )
                previous_listing_url = _prefer_context_url(
                    listing_document.final_url,
                    page_url,
                )
            except Exception as exc:
                security_detected = bool(
                    getattr(exc, "security_detected", False)
                )
                security_reason = str(
                    getattr(exc, "security_reason", "") or ""
                )
                page_diagnostic["fetchStatus"] = (
                    "blocked" if security_detected else "failed"
                )
                page_diagnostic["httpStatus"] = getattr(
                    exc,
                    "status_code",
                    None,
                )
                page_diagnostic["finalUrl"] = str(
                    getattr(exc, "final_url", "") or ""
                )
                page_diagnostic["securityPageDetected"] = security_detected
                page_diagnostic["securityReason"] = security_reason
                page_diagnostic["error"] = str(exc)[:300]
                if security_detected:
                    _record_blocked_page(
                        diagnostics,
                        page_type="listing",
                        url=page_url,
                        reason=security_reason or str(exc)[:120],
                    )
                    _record_rate_limit(
                        diagnostics,
                        phase="listing",
                        url=page_url,
                        exc=exc,
                        request_stat=page_diagnostic,
                    )
                    diagnostics["rateLimitStoppedPhase"] = "listing"
                    message = (
                        f"UCAS listing page {page_number} was blocked by "
                        f"a security page: {security_reason or str(exc)[:200]}"
                    )
                    diagnostics["errors"].append(message)
                    warnings.append(message)
                    diagnostics["paginationStoppedReason"] = (
                        "security_page_detected"
                    )
                    break
                consecutive_failures += 1
                message = (
                    f"UCAS listing page {page_number} fetch failed: "
                    f"{str(exc)[:300]}"
                )
                diagnostics["errors"].append(message)
                warnings.append(message)
                if consecutive_failures >= max(
                    1,
                    int(max_consecutive_failures),
                ):
                    diagnostics["paginationStoppedReason"] = (
                        "repeated_fetch_failures"
                    )
                    break
                page_number += 1
                continue

            diagnostics["listingPagesFetched"] += 1
            fetched_page_numbers.append(page_number)
            parsed = parse_ucas_listing_page(
                listing_html,
                page_url,
                page_number,
            )
            page_diagnostic.update(
                {
                    "cardsSeen": parsed.cards_seen,
                    "cardsParsed": len(parsed.rows),
                    "uniqueCourseUrlsParsed": len(
                        {
                            normalize_ucas_course_url(
                                row.program_url,
                                page_url,
                            )
                            for row in parsed.rows
                            if row.program_url
                        }
                    ),
                    "cardsWithoutRows": parsed.cards_without_rows,
                    "expectedResultCount": parsed.expected_result_count,
                    "parsedCurrentPage": parsed.current_page,
                    "parsedCurrentPageFromSignal": (
                        parsed.current_page_from_signal
                    ),
                    "lastPage": parsed.last_page,
                    "paginationPageNumbers": list(
                        parsed.pagination_page_numbers
                    ),
                    "nextPageNumber": parsed.next_page_number,
                    "paginationSignalSource": (
                        parsed.pagination_signal_source
                    ),
                    "parserWarnings": list(parsed.parser_warnings),
                    "parserErrors": list(parsed.parser_errors),
                }
            )
            diagnostics["listingPagesParsed"] += 1
            diagnostics["parsedCurrentPage"] = parsed.current_page
            diagnostics["listingCardsSeen"] += parsed.cards_seen
            diagnostics["listingCardsParsed"] += len(parsed.rows)
            diagnostics["listingCardsWithoutRows"] += (
                parsed.cards_without_rows
            )
            diagnostics["listingRowsFound"] += len(parsed.rows)
            if parsed.parser_errors:
                diagnostics["errors"].extend(parsed.parser_errors)
            if parsed.parser_warnings:
                warnings.extend(parsed.parser_warnings)
            if (
                parsed.current_page_from_signal
                and parsed.current_page != page_number
            ):
                mismatch = (
                    f"Requested UCAS listing page {page_number}, but the "
                    f"page identified itself as page {parsed.current_page}."
                )
                page_diagnostic["parserErrors"].append(mismatch)
                diagnostics["errors"].append(mismatch)

            for discovered_page, discovered_url in (
                parsed.pagination_page_urls.items()
            ):
                discovered_page_urls[discovered_page] = (
                    build_ucas_page_url(
                        normalized_seed_url,
                        discovered_page,
                    )
                )

            if parsed.last_page is not None:
                last_page_signal = parsed.last_page
                diagnostics["lastPageDetected"] = last_page_signal
                diagnostics["parsedTotalPages"] = last_page_signal
                diagnostics["listingPagesExpected"] = last_page_signal

            if parsed.expected_result_count is not None:
                existing_expected = diagnostics.get("expectedResultCount")
                if existing_expected is None:
                    diagnostics["expectedResultCount"] = (
                        parsed.expected_result_count
                    )
                    diagnostics["expectedProviderResultCount"] = (
                        parsed.expected_result_count
                    )
                    diagnostics["expectedCountConfidence"] = (
                        "visible_result_count"
                    )
                    diagnostics["expectedResultCountSource"] = (
                        "visible_result_count"
                    )
                    if (
                        diagnostics["listingPagesExpected"] is None
                        and parsed.cards_seen > 0
                    ):
                        diagnostics["listingPagesExpected"] = math.ceil(
                            parsed.expected_result_count
                            / parsed.cards_seen
                        )
                elif existing_expected != parsed.expected_result_count:
                    warning = (
                        "UCAS result count changed between listing pages: "
                        f"{existing_expected} then "
                        f"{parsed.expected_result_count}."
                    )
                    diagnostics["warnings"].append(warning)
                    warnings.append(warning)

            if not parsed.rows:
                expected_count = diagnostics.get("expectedResultCount")
                if expected_count == 0 and not all_rows:
                    diagnostics["paginationStoppedReason"] = (
                        "expected_zero_results"
                    )
                    diagnostics["paginationTraversalComplete"] = True
                elif (
                    expected_count is not None
                    and len(all_rows) == expected_count
                ):
                    diagnostics["paginationStoppedReason"] = (
                        "expected_count_reached"
                    )
                    diagnostics["paginationTraversalComplete"] = True
                elif expected_count is not None or (
                    last_page_signal is not None
                    and page_number <= last_page_signal
                ):
                    diagnostics["paginationStoppedReason"] = (
                        "premature_empty_page"
                    )
                else:
                    diagnostics["paginationStoppedReason"] = (
                        "no_valid_course_rows"
                    )
                break

            full_page_course_set = frozenset(
                normalize_ucas_course_url(row.program_url, page_url)
                for row in parsed.rows
                if row.program_url
            )
            if full_page_course_set:
                repeated_from_page = seen_full_page_course_sets.get(
                    full_page_course_set
                )
                if repeated_from_page is not None:
                    repeated_count = len(parsed.rows)
                    page_diagnostic["repeatedCourseSetFromPage"] = (
                        repeated_from_page
                    )
                    page_diagnostic["duplicateCourseUrls"] = repeated_count
                    diagnostics["duplicateRowsSkipped"] += repeated_count
                    diagnostics["paginationStoppedReason"] = (
                        "repeated_full_page_course_url_set"
                    )
                    break
                seen_full_page_course_sets[full_page_course_set] = (
                    page_number
                )

            new_rows = []
            duplicate_rows_on_page = 0
            rows_excluded_by_cap = 0
            for row in parsed.rows:
                normalized_course_url = normalize_ucas_course_url(
                    row.program_url,
                    page_url,
                )
                if normalized_course_url in seen_course_urls:
                    duplicate_rows_on_page += 1
                    continue
                seen_course_urls.add(normalized_course_url)
                row.program_url = normalized_course_url
                row.detail_url = normalized_course_url
                if len(all_rows) + len(new_rows) >= course_limit:
                    rows_excluded_by_cap += 1
                    continue
                new_rows.append(row)

            diagnostics["duplicateRowsSkipped"] += duplicate_rows_on_page
            diagnostics["rowsExcludedByCap"] += rows_excluded_by_cap
            page_diagnostic["newUniqueRows"] = len(new_rows)
            page_diagnostic["duplicateCourseUrls"] = duplicate_rows_on_page
            page_diagnostic["rowsExcludedByCap"] = rows_excluded_by_cap

            if not new_rows:
                diagnostics["paginationStoppedReason"] = (
                    "max_course_cap_reached"
                    if rows_excluded_by_cap
                    else "course_urls_repeated"
                )
                break
            all_rows.extend(new_rows)

            expected_count = diagnostics.get("expectedResultCount")
            if expected_count is not None and len(all_rows) >= expected_count:
                diagnostics["paginationStoppedReason"] = (
                    "expected_count_reached"
                    if len(all_rows) == expected_count
                    else "expected_count_exceeded"
                )
                diagnostics["paginationTraversalComplete"] = (
                    len(all_rows) == expected_count
                )
                break
            if len(all_rows) >= course_limit:
                diagnostics["paginationStoppedReason"] = (
                    "max_course_cap_reached"
                )
                break
            if last_page_signal is not None and page_number >= last_page_signal:
                diagnostics["paginationStoppedReason"] = "last_page_reached"
                expected_pages = list(range(1, last_page_signal + 1))
                diagnostics["paginationTraversalComplete"] = (
                    initial_page_number == 1
                    and fetched_page_numbers == expected_pages
                )
                if diagnostics["paginationTraversalComplete"]:
                    diagnostics["expectedCountConfidence"] = (
                        diagnostics.get("expectedCountConfidence")
                        if diagnostics.get("expectedResultCount") is not None
                        else "fully_traversed_page_count"
                    )
                break
            if (
                parsed.next_page_number is not None
                and parsed.next_page_number > page_number
            ):
                page_number = parsed.next_page_number
            else:
                higher_discovered_pages = sorted(
                    candidate
                    for candidate in discovered_page_urls
                    if candidate > page_number
                )
                page_number = (
                    higher_discovered_pages[0]
                    if higher_discovered_pages
                    else page_number + 1
                )
        else:
            diagnostics["paginationStoppedReason"] = "max_page_cap_reached"

        all_rows = all_rows[:course_limit]
        diagnostics["uniqueCourses"] = len(all_rows)
        if (
            len(all_rows) >= course_limit
            and diagnostics["paginationStoppedReason"]
            not in {
                "last_page_reached",
                "expected_count_reached",
                "expected_zero_results",
            }
        ):
            diagnostics["paginationStoppedReason"] = "max_course_cap_reached"

        diagnostics["detailConcurrencyRequested"] = max(
            1,
            int(detail_concurrency),
        )
        diagnostics["detailConcurrencyUsed"] = 1

        if (
            all_rows
            and diagnostics.get("paginationBlocked")
            and not UCAS_CONTINUE_FEES_AFTER_LISTING_RATE_LIMIT
        ):
            diagnostics["rateLimitStoppedPhase"] = (
                diagnostics.get("rateLimitStoppedPhase") or "listing"
            )
            diagnostics["feePhaseStoppedReason"] = (
                "listing_rate_limited_fee_phase_skipped"
            )
            message = (
                "UCAS listing pagination was rate-limited; skipped fee "
                "detail requests to avoid hammering UCAS."
            )
            diagnostics["warnings"].append(message)
            warnings.append(message)
            for row in all_rows:
                _mark_fee_skipped(
                    row,
                    diagnostics,
                    status="fee_not_attempted_due_to_listing_block",
                    reason=message,
                )
            return _finalize_ucas_result(all_rows, diagnostics, warnings)

        previous_detail_url = previous_listing_url or normalized_seed_url
        consecutive_detail_rate_limits = 0
        fee_phase_stopped = False

        for index, row in enumerate(all_rows):
            if fee_phase_stopped:
                reason = (
                    "UCAS fee detail phase stopped after repeated "
                    "rate-limit/security responses."
                )
                _mark_fee_skipped(
                    row,
                    diagnostics,
                    status="fee_not_attempted_due_to_rate_limit",
                    reason=reason,
                )
                diagnostics["feeFetchSkippedDueToRateLimitUrls"].append(
                    row.program_url
                )
                continue

            diagnostics["detailFeePagesAttempted"] += 1
            fee_stat = _new_fee_page_stat(row)
            _append_fee_page_stat(diagnostics, fee_stat)
            try:
                detail_document = await fetch_ucas_document(
                    client,
                    row.program_url,
                    referer=previous_detail_url or normalized_seed_url,
                    phase_delay_ms=UCAS_DETAIL_DELAY_MS,
                    enable_delays=polite_delays_enabled,
                    request_stat=fee_stat,
                )
                detail_html = detail_document.html
                diagnostics["detailFeePagesFetched"] += 1
                row.fee_fetch_status = "fetched"
                fee_stat["fetchStatus"] = "fetched"
                fee_stat["httpStatus"] = detail_document.status_code
                fee_stat["finalUrl"] = detail_document.final_url
                fee_stat["retryCount"] = detail_document.retry_count
                fee_stat["backoffAppliedMs"] = (
                    detail_document.backoff_applied_ms
                )
                fee_stat["backoffApplied"] = bool(
                    detail_document.backoff_applied_ms
                )
                fee_stat["retryAfter"] = detail_document.retry_after_seconds
                fee_stat["feeSectionFound"] = _ucas_fee_section_found(
                    detail_html
                )
                previous_detail_url = _prefer_context_url(
                    detail_document.final_url,
                    row.program_url,
                )
                consecutive_detail_rate_limits = 0
            except Exception as exc:
                security_detected = bool(
                    getattr(exc, "security_detected", False)
                )
                security_reason = str(
                    getattr(exc, "security_reason", "") or ""
                )
                row.fee_fetch_status = "failed"
                row.fee = UcasFeeData(
                    fee_status="fee_fetch_failed",
                    fee_notes=str(exc)[:300],
                )
                fee_stat["fetchStatus"] = (
                    "blocked" if security_detected else "failed"
                )
                fee_stat["httpStatus"] = getattr(exc, "status_code", None)
                fee_stat["finalUrl"] = str(
                    getattr(exc, "final_url", "") or ""
                )
                fee_stat["securityPageDetected"] = security_detected
                fee_stat["securityReason"] = security_reason
                fee_stat["parsedFeeStatus"] = "fee_fetch_failed"
                fee_stat["parserErrors"].append(str(exc)[:300])
                if security_detected:
                    consecutive_detail_rate_limits += 1
                    _record_blocked_page(
                        diagnostics,
                        page_type="fee",
                        url=row.program_url,
                        reason=security_reason or str(exc)[:120],
                    )
                    _record_rate_limit(
                        diagnostics,
                        phase="fee",
                        url=row.program_url,
                        exc=exc,
                        request_stat=fee_stat,
                    )
                else:
                    consecutive_detail_rate_limits = 0
                message = (
                    f"UCAS fee fetch failed for {row.program_url}: "
                    f"{str(exc)[:200]}"
                )
                diagnostics["errors"].append(message)
                warnings.append(message)
                if (
                    security_detected
                    and consecutive_detail_rate_limits
                    >= max(1, int(UCAS_MAX_CONSECUTIVE_429))
                ):
                    remaining_count = max(0, len(all_rows) - index - 1)
                    diagnostics["rateLimitStoppedPhase"] = "fee"
                    diagnostics["feePhaseStoppedReason"] = (
                        "detail_rate_limit_safety_stop"
                    )
                    stop_message = (
                        "UCAS fee detail phase stopped after "
                        f"{consecutive_detail_rate_limits} consecutive "
                        "rate-limit/security response(s); "
                        f"{remaining_count} remaining row(s) will be marked "
                        "fee_not_attempted_due_to_rate_limit."
                    )
                    diagnostics["warnings"].append(stop_message)
                    warnings.append(stop_message)
                    fee_phase_stopped = True
                continue
            try:
                row.fee = parse_ucas_fee_page(detail_html)
                fee_stat["parsedFeeStatus"] = row.fee.fee_status
                fee_stat["parserWarnings"] = list(
                    row.fee.parser_warnings
                )
                if row.fee.fee_status == "fee_parse_failed":
                    fee_stat["parserErrors"].append(
                        row.fee.fee_notes
                        or "UCAS fee parser could not classify the fee state."
                    )
            except Exception as exc:
                row.fee = UcasFeeData(
                    fee_status="fee_parse_failed",
                    fee_notes=str(exc)[:300],
                    parser_warnings=[
                        f"Unexpected UCAS fee parser failure: {str(exc)[:300]}"
                    ],
                )
                fee_stat["parsedFeeStatus"] = "fee_parse_failed"
                fee_stat["parserErrors"].append(str(exc)[:300])

        return _finalize_ucas_result(all_rows, diagnostics, warnings)
    finally:
        if owns_client:
            await client.aclose()


def build_ucas_extract_response(
    result: UcasExtractionResult,
    *,
    seed_url: str,
    requested_mode: str,
    debug_requested: bool,
    extract_details_requested: bool,
    started_at: datetime,
    started_monotonic: float,
) -> ExtractResponse:
    """Return UCAS data through the existing catalog-compatible contract."""
    catalog_rows = [row.to_catalog_row() for row in result.rows]
    programme_rows = [row.to_programme_row() for row in result.rows]
    incomplete = bool(
        result.partial
        or not result.diagnostics.get("ucasComplete", False)
    )
    completed_at = datetime.now(timezone.utc)
    runtime_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
    response_meta = ExtractionResponseMeta(
        routeName="/extract",
        handlerName="extract_ucas_static",
        sourceSeedUrl=seed_url,
        canonicalSeedUrl=seed_url,
        extractionMode="catalog",
        extractDetailsRequested=extract_details_requested,
        debugRequested=debug_requested,
        partial=incomplete,
        rowCount=len(catalog_rows),
        catalogRowCount=len(catalog_rows),
        programmeCount=len(programme_rows),
        candidateCount=len(catalog_rows),
        startedAt=started_at.isoformat(),
        completedAt=completed_at.isoformat(),
        runtimeMs=runtime_ms,
        backendPatch="ucas_static_connector_v1",
    )
    diagnostics = dict(result.diagnostics)
    diagnostics["requestedExtractionMode"] = requested_mode
    diagnostics["returnedExtractionMode"] = "catalog"
    warnings = list(result.warnings)
    if diagnostics.get("ucasRateLimited"):
        recommendation = (
            "UCAS rate-limited the synchronous static connector; use the "
            "/ucas/jobs background route for slow resumable fee-complete "
            "extraction."
        )
        if recommendation not in warnings:
            warnings.append(recommendation)

    return ExtractResponse(
        programs=programme_rows,
        programCount=len(programme_rows),
        programmes=programme_rows,
        programmeCount=len(programme_rows),
        extractionMode="catalog",
        catalogRows=catalog_rows,
        catalogRowCount=len(catalog_rows),
        warnings=warnings,
        modelUsed="",
        source="ucas static deterministic connector",
        debug=debug_requested,
        pageType=diagnostics.get("ucasSeedType", "unknown"),
        responseMeta=response_meta,
        partial=incomplete,
        normalExtractionAttempted=False,
        normalExtractionReturnedRows=len(catalog_rows),
        candidateFallbackRowsCreated=0,
        candidateDiscoveryOnly=False,
        finalOutputSource="ucas_static",
        debugExtractionMode={
            "requested": requested_mode,
            "normalized": "catalog",
            "ucasOverride": True,
        },
        debugCatalogExtraction=diagnostics,
        ucasMode=True,
        ucasDetected=True,
        ucasComplete=bool(diagnostics.get("ucasComplete", False)),
        ucasValidationStatus=diagnostics.get(
            "ucasValidationStatus",
            "incomplete",
        ),
        staticOnly=True,
        llmUsed=False,
        playwrightUsed=False,
        ucasDiagnostics=diagnostics,
    )


def build_ucas_crawl_response(
    result: UcasExtractionResult,
    *,
    seed_url: str,
    requested_mode: str,
    debug_requested: bool,
    extract_details_requested: bool,
    started_at: datetime,
    started_monotonic: float,
) -> CrawlResponse:
    """Expose the same connector safely through the public /crawl route."""
    catalog_rows = [row.to_catalog_row() for row in result.rows]
    programme_rows = [row.to_programme_row() for row in result.rows]
    incomplete = bool(
        result.partial
        or not result.diagnostics.get("ucasComplete", False)
    )
    completed_at = datetime.now(timezone.utc)
    runtime_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
    diagnostics = dict(result.diagnostics)
    diagnostics["requestedExtractionMode"] = requested_mode
    diagnostics["returnedExtractionMode"] = "catalog"
    warnings = list(result.warnings)
    if diagnostics.get("ucasRateLimited"):
        recommendation = (
            "UCAS rate-limited the synchronous static connector; use the "
            "/ucas/jobs background route for slow resumable fee-complete "
            "extraction."
        )
        if recommendation not in warnings:
            warnings.append(recommendation)
    response_meta = ExtractionResponseMeta(
        routeName="/crawl",
        handlerName="crawl_ucas_static",
        sourceSeedUrl=seed_url,
        canonicalSeedUrl=seed_url,
        extractionMode="catalog",
        extractDetailsRequested=extract_details_requested,
        debugRequested=debug_requested,
        partial=incomplete,
        rowCount=len(catalog_rows),
        catalogRowCount=len(catalog_rows),
        programmeCount=len(programme_rows),
        candidateCount=len(catalog_rows),
        startedAt=started_at.isoformat(),
        completedAt=completed_at.isoformat(),
        runtimeMs=runtime_ms,
        backendPatch="ucas_static_connector_v1",
    )
    return CrawlResponse(
        seedUrl=seed_url,
        extractionMode="catalog",
        programmes=programme_rows,
        programmeCount=len(programme_rows),
        programs=programme_rows,
        programCount=len(programme_rows),
        catalogRows=catalog_rows,
        catalogRowCount=len(catalog_rows),
        warnings=warnings,
        modelUsed="",
        source="ucas static deterministic connector",
        debug=debug_requested,
        partial=incomplete,
        partialReason=(
            "UCAS completeness validation did not pass; partial rows returned."
            if incomplete
            else ""
        ),
        depthOneStatus="partial" if incomplete else "complete",
        depthOneStatusReason=(
            diagnostics.get("ucasValidationStatus", "incomplete")
            if incomplete
            else "ucas_static_connector"
        ),
        depthOneReady=not incomplete,
        responseMeta=response_meta,
        finalOutputSource="ucas_static",
        ucasMode=True,
        ucasDetected=True,
        ucasComplete=bool(diagnostics.get("ucasComplete", False)),
        ucasValidationStatus=diagnostics.get(
            "ucasValidationStatus",
            "incomplete",
        ),
        staticOnly=True,
        llmUsed=False,
        playwrightUsed=False,
        ucasDiagnostics=diagnostics,
    )
