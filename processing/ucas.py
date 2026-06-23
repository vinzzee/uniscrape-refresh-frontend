"""
Deterministic UCAS source connector.

This module is intentionally isolated from UniScrape's universal rendering,
discovery, enrichment, classification, and model-extraction pipelines. UCAS
requests use static HTTP only and detail pages are inspected only for fees.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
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
    UCAS_DETAIL_CONCURRENCY,
    UCAS_HTTP_RETRIES,
    UCAS_HTTP_TIMEOUT_SECONDS,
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
        or bool(UCAS_DETAIL_PATH_RE.match(normalized_path))
    )


def ucas_seed_type(url: str) -> Optional[str]:
    if not is_ucas_url(url):
        return None
    path = (urlparse(str(url)).path or "/").rstrip("/") or "/"
    return "listing" if path in UCAS_LISTING_PATHS else "detail"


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

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        attr_map = {str(key): str(value or "") for key, value in attrs}
        href = attr_map.get("href", "")
        if href:
            self.links.append(attr_map)

    def handle_data(self, data):
        if data and data.strip():
            self.text_parts.append(data.strip())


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
    fee_status: str = "no_fee_found"
    fee_basis: str = ""
    fee_notes: str = ""
    raw_fee_rows: list[dict] = field(default_factory=list)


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
    ucas_tariff_raw: str = ""
    ucas_tariff_min: Optional[int] = None
    ucas_tariff_max: Optional[int] = None
    listing_page_number: Optional[int] = None
    source_listing_url: str = ""
    fee: UcasFeeData = field(default_factory=UcasFeeData)

    def to_catalog_row(self) -> CatalogCourseRow:
        extras = {
            "program_name": self.program_name,
            "university_name": self.university_name,
            "program_url": self.program_url,
            "qualification": self.qualification,
            "study_mode": self.study_mode,
            "start_date_or_month": self.start_date_or_month,
            "ucas_tariff_raw": self.ucas_tariff_raw,
            "ucas_tariff_min": self.ucas_tariff_min,
            "ucas_tariff_max": self.ucas_tariff_max,
            "listing_page_number": self.listing_page_number,
            "source_listing_url": self.source_listing_url,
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
    last_page: Optional[int] = None


def parse_ucas_listing_page(
    html: str,
    source_url: str,
    page_number: int,
) -> UcasListingParseResult:
    """Parse server-rendered UCAS course cards without generic discovery."""
    parser = _ArticleTreeParser()
    parser.feed(str(html or ""))
    rows: list[UcasCourseRecord] = []

    for article in parser.articles:
        href, linked_title = _course_link_from_article(article)
        if not href:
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
            )
        )

    signal_parser = _PageSignalParser()
    signal_parser.feed(str(html or ""))
    visible_text = _clean_text(" ".join(signal_parser.text_parts))
    current_page = page_number
    last_page = None
    page_signal = re.search(
        r"\bPage\s+(\d+)\s+of\s+(\d+)\b",
        visible_text,
        flags=re.IGNORECASE,
    )
    if page_signal:
        current_page = int(page_signal.group(1))
        last_page = int(page_signal.group(2))
    linked_last_pages = []
    for link in signal_parser.links:
        href = link.get("href", "")
        link_signal = " ".join(
            [
                link.get("rel", ""),
                link.get("aria-label", ""),
                link.get("title", ""),
            ]
        )
        if not re.search(r"\blast\b", link_signal, re.IGNORECASE):
            continue
        for key, value in parse_qsl(
            urlparse(urljoin(source_url, href)).query,
            keep_blank_values=True,
        ):
            if key.lower() == "page" and str(value).isdigit():
                linked_last_pages.append(int(value))
    if linked_last_pages:
        last_page = max(last_page or 0, max(linked_last_pages))

    return UcasListingParseResult(
        rows=rows,
        current_page=current_page,
        last_page=last_page,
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
            fee_status="no_fee_section",
            fee_notes="Fees and funding section was not found.",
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

    if concrete_rows:
        preferred = concrete_rows[0]
        result.preferred_fee_raw = preferred.get("fee_raw", "")
        result.preferred_fee_amount = preferred.get("fee_amount")
        result.preferred_fee_type = (
            f"fallback:{_clean_text(preferred.get('label', ''))}"
            if _clean_text(preferred.get("label", ""))
            else "fallback"
        )
        result.fee_status = "fallback_fee"
        result.fee_notes = (
            "No international-like fee row was listed; used the first concrete "
            "fee as a non-inferred fallback."
        )
        return result

    result.fee_status = "no_fee_found"
    result.fee_notes = "No concrete fee row was found in the Fees and funding section."
    return result


class UcasFetchError(RuntimeError):
    pass


async def fetch_ucas_html(
    client: httpx.AsyncClient,
    url: str,
    *,
    retries: int = UCAS_HTTP_RETRIES,
) -> str:
    last_error: Optional[Exception] = None
    attempts = max(1, int(retries) + 1)
    for attempt in range(attempts):
        try:
            response = await client.get(url)
            if response.status_code in {429, 500, 502, 503, 504}:
                raise UcasFetchError(
                    f"UCAS returned retryable HTTP {response.status_code}."
                )
            response.raise_for_status()
            return response.text
        except (httpx.HTTPError, UcasFetchError) as exc:
            last_error = exc
            if attempt + 1 >= attempts:
                break
            await asyncio.sleep(min(0.25 * (2**attempt), 1.0))
    raise UcasFetchError(str(last_error or "UCAS static fetch failed."))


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
        "staticOnly": True,
        "llmUsed": False,
        "playwrightUsed": False,
        "listingPagesFetched": 0,
        "listingRowsFound": 0,
        "uniqueCourses": 0,
        "detailFeePagesAttempted": 0,
        "detailFeePagesFetched": 0,
        "feesFound": 0,
        "sameAcrossListedRegionsCount": 0,
        "internationalFeesFound": 0,
        "fallbackFeesUsed": 0,
        "noFeeProvidedCount": 0,
        "optionRequiredCount": 0,
        "feeFetchFailureCount": 0,
        "paginationStoppedReason": "",
        "errors": [],
        "warnings": [],
    }


def _update_fee_diagnostics(diagnostics: dict, rows: list[UcasCourseRecord]):
    diagnostics["feesFound"] = sum(
        1 for row in rows if row.fee.preferred_fee_raw
    )
    diagnostics["sameAcrossListedRegionsCount"] = sum(
        1
        for row in rows
        if row.fee.fee_status == "same_across_listed_regions"
    )
    diagnostics["internationalFeesFound"] = sum(
        1
        for row in rows
        if row.fee.fee_status == "international_fee_found"
        or bool(row.fee.international_fee_raw)
    )
    diagnostics["fallbackFeesUsed"] = sum(
        1 for row in rows if row.fee.fee_status == "fallback_fee"
    )
    diagnostics["noFeeProvidedCount"] = sum(
        1 for row in rows if row.fee.fee_status == "no_fee_provided"
    )
    diagnostics["optionRequiredCount"] = sum(
        1 for row in rows if row.fee.fee_status == "option_required"
    )
    diagnostics["feeFetchFailureCount"] = sum(
        1 for row in rows if row.fee.fee_status == "fee_fetch_failed"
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
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml",
            },
        )

    try:
        if seed_type == "detail":
            diagnostics["detailFeePagesAttempted"] = 1
            row = UcasCourseRecord(
                program_url=normalize_ucas_course_url(seed_url),
            )
            try:
                detail_html = await fetch_ucas_html(client, seed_url)
                diagnostics["detailFeePagesFetched"] = 1
                row.fee = parse_ucas_fee_page(detail_html)
            except Exception as exc:
                row.fee = UcasFeeData(
                    fee_status="fee_fetch_failed",
                    fee_notes=str(exc)[:300],
                )
                diagnostics["errors"].append(
                    f"UCAS detail fee fetch failed: {str(exc)[:300]}"
                )
            diagnostics["uniqueCourses"] = 1
            diagnostics["paginationStoppedReason"] = "direct_detail"
            rows = [row]
            _update_fee_diagnostics(diagnostics, rows)
            diagnostics["warnings"] = warnings
            return UcasExtractionResult(
                rows=rows,
                diagnostics=diagnostics,
                warnings=warnings,
                partial=bool(diagnostics["errors"]),
            )

        all_rows: list[UcasCourseRecord] = []
        seen_page_urls: set[str] = set()
        seen_course_urls: set[str] = set()
        page_number = initial_ucas_page(seed_url)
        consecutive_failures = 0
        last_page_signal: Optional[int] = None

        while diagnostics["listingPagesFetched"] < max(1, int(max_pages)):
            if len(all_rows) >= max(1, int(max_courses)):
                diagnostics["paginationStoppedReason"] = "max_course_cap_reached"
                break
            page_url = build_ucas_page_url(seed_url, page_number)
            normalized_page_url = page_url.lower()
            if normalized_page_url in seen_page_urls:
                diagnostics["paginationStoppedReason"] = "page_url_repeated"
                break
            seen_page_urls.add(normalized_page_url)

            try:
                listing_html = await fetch_ucas_html(client, page_url)
                consecutive_failures = 0
            except Exception as exc:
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
            parsed = parse_ucas_listing_page(
                listing_html,
                page_url,
                page_number,
            )
            diagnostics["listingRowsFound"] += len(parsed.rows)
            if not parsed.rows:
                diagnostics["paginationStoppedReason"] = "no_valid_course_rows"
                break
            if parsed.last_page is not None:
                last_page_signal = parsed.last_page

            new_rows = []
            for row in parsed.rows:
                normalized_course_url = normalize_ucas_course_url(
                    row.program_url,
                    page_url,
                )
                if normalized_course_url in seen_course_urls:
                    continue
                seen_course_urls.add(normalized_course_url)
                row.program_url = normalized_course_url
                new_rows.append(row)
                if len(all_rows) + len(new_rows) >= max(
                    1,
                    int(max_courses),
                ):
                    break

            if not new_rows:
                diagnostics["paginationStoppedReason"] = (
                    "course_urls_repeated"
                )
                break
            all_rows.extend(new_rows)

            if last_page_signal is not None and page_number >= last_page_signal:
                diagnostics["paginationStoppedReason"] = "last_page_reached"
                break
            page_number += 1
        else:
            diagnostics["paginationStoppedReason"] = "max_page_cap_reached"

        all_rows = deduplicate_ucas_rows(all_rows)[: max(1, int(max_courses))]
        diagnostics["uniqueCourses"] = len(all_rows)
        if (
            len(all_rows) >= max(1, int(max_courses))
            and diagnostics["paginationStoppedReason"]
            not in {"last_page_reached", "no_valid_course_rows"}
        ):
            diagnostics["paginationStoppedReason"] = "max_course_cap_reached"

        semaphore = asyncio.Semaphore(max(1, int(detail_concurrency)))

        async def add_fee(row: UcasCourseRecord):
            diagnostics["detailFeePagesAttempted"] += 1
            async with semaphore:
                try:
                    detail_html = await fetch_ucas_html(
                        client,
                        row.program_url,
                    )
                    diagnostics["detailFeePagesFetched"] += 1
                    row.fee = parse_ucas_fee_page(detail_html)
                except Exception as exc:
                    row.fee = UcasFeeData(
                        fee_status="fee_fetch_failed",
                        fee_notes=str(exc)[:300],
                    )
                    message = (
                        f"UCAS fee fetch failed for {row.program_url}: "
                        f"{str(exc)[:200]}"
                    )
                    diagnostics["errors"].append(message)
                    warnings.append(message)

        await asyncio.gather(*(add_fee(row) for row in all_rows))
        _update_fee_diagnostics(diagnostics, all_rows)
        diagnostics["warnings"] = list(warnings)
        return UcasExtractionResult(
            rows=all_rows,
            diagnostics=diagnostics,
            warnings=warnings,
            partial=bool(diagnostics["errors"]),
        )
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
        partial=result.partial,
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

    return ExtractResponse(
        programs=programme_rows,
        programCount=len(programme_rows),
        programmes=programme_rows,
        programmeCount=len(programme_rows),
        extractionMode="catalog",
        catalogRows=catalog_rows,
        catalogRowCount=len(catalog_rows),
        warnings=result.warnings,
        modelUsed="",
        source="ucas static deterministic connector",
        debug=debug_requested,
        pageType=diagnostics.get("ucasSeedType", "unknown"),
        responseMeta=response_meta,
        partial=result.partial,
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
    completed_at = datetime.now(timezone.utc)
    runtime_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
    diagnostics = dict(result.diagnostics)
    diagnostics["requestedExtractionMode"] = requested_mode
    diagnostics["returnedExtractionMode"] = "catalog"
    response_meta = ExtractionResponseMeta(
        routeName="/crawl",
        handlerName="crawl_ucas_static",
        sourceSeedUrl=seed_url,
        canonicalSeedUrl=seed_url,
        extractionMode="catalog",
        extractDetailsRequested=extract_details_requested,
        debugRequested=debug_requested,
        partial=result.partial,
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
        warnings=result.warnings,
        modelUsed="",
        source="ucas static deterministic connector",
        debug=debug_requested,
        partial=result.partial,
        partialReason=(
            "One or more UCAS static fetches failed; partial results returned."
            if result.partial
            else ""
        ),
        depthOneStatus="complete",
        depthOneStatusReason="ucas_static_connector",
        depthOneReady=True,
        responseMeta=response_meta,
        finalOutputSource="ucas_static",
        ucasMode=True,
        ucasDetected=True,
        staticOnly=True,
        llmUsed=False,
        playwrightUsed=False,
        ucasDiagnostics=diagnostics,
    )
