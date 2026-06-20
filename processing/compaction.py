import re

from config import MAX_EXTRACTION_MARKDOWN_CHARS

MARKDOWN_COMPACTION_POSITIVE_SIGNALS = [
    ("entry requirements", 18, "entry requirements"),
    ("admission requirements", 16, "entry requirements"),
    ("academic requirements", 14, "entry requirements"),
    ("english language requirements", 18, "English language requirements"),
    ("english language", 12, "English language"),
    ("ielts", 10, "IELTS"),
    ("toefl", 8, "TOEFL"),
    ("pte", 8, "PTE"),
    ("duolingo", 8, "Duolingo"),
    ("fees and funding", 18, "fees and funding"),
    ("international tuition", 16, "international tuition"),
    ("international fee", 14, "fees"),
    ("tuition fee", 12, "fees"),
    ("tuition", 8, "tuition"),
    ("home fee", 10, "fees"),
    ("eu fee", 8, "fees"),
    ("scholarship", 9, "scholarships"),
    ("funding", 8, "funding"),
    ("financial aid", 8, "financial aid"),
    ("duration", 14, "duration"),
    ("course duration", 16, "duration"),
    ("length", 6, "duration"),
    ("study mode", 14, "study mode"),
    ("mode of study", 14, "study mode"),
    ("full-time", 8, "study mode"),
    ("part-time", 8, "study mode"),
    ("online", 5, "study mode"),
    ("on campus", 6, "study mode"),
    ("blended", 6, "study mode"),
    ("start date", 14, "start date"),
    ("start dates", 14, "start date"),
    ("intake", 12, "intake"),
    ("term", 5, "term"),
    ("semester", 5, "semester"),
    ("entry date", 8, "start date"),
    ("modules", 14, "modules"),
    ("course structure", 14, "course structure"),
    ("what you will study", 14, "modules"),
    ("credits", 8, "credits"),
    ("ects", 8, "ECTS"),
    ("course summary", 14, "course summary"),
    ("programme overview", 14, "programme overview"),
    ("program overview", 14, "program overview"),
    ("course overview", 12, "course overview"),
    ("qualification", 9, "qualification"),
    ("award", 7, "award"),
    ("degree type", 7, "degree type"),
    ("campus", 7, "campus"),
    ("location", 7, "location"),
    ("international students", 10, "international students"),
    ("how to apply", 9, "how to apply"),
    ("application", 6, "application"),
    ("ucas", 8, "UCAS"),
    ("undergraduate", 5, "undergraduate"),
    ("postgraduate", 5, "postgraduate"),
]

MARKDOWN_COMPACTION_NOISE_SIGNALS = [
    "cookie",
    "privacy policy",
    "accessibility",
    "social media",
    "share this page",
    "open days",
    "events",
    "chat with us",
    "request prospectus",
    "breadcrumb",
    "breadcrumbs",
    "footer",
    "navigation",
    " menu ",
    "search",
    "sign in",
    "copyright",
    "terms and conditions",
    "newsletter",
    "follow us",
]

MARKDOWN_COMPACTION_DEGREE_RE = re.compile(
    r"\b(MSc|MA|MBA|MEng|MRes|MPhil|LLM|PhD|DPhil|DBA|BSc|BA|BEng|BBA|LLB|"
    r"PgDip|PgCert|HND|HNC|Foundation|Diploma|Certificate)\b",
    re.IGNORECASE,
)

def normalize_markdown_section_for_dedupe(text: str) -> str:
    cleaned = str(text or "").lower()
    cleaned = re.sub(r"<!--.*?-->", " ", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"https?://\S+", " ", cleaned)
    cleaned = re.sub(r"[^a-z0-9\s]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:4000]

def extract_markdown_section_title(text: str) -> str:
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if re.match(r"^#{1,6}\s+", stripped):
            return re.sub(r"^#{1,6}\s+", "", stripped).strip()[:160]
        return stripped[:160]
    return ""

def markdown_blocks_for_compaction(text: str) -> list[str]:
    """
    Split markdown into paragraphs while keeping table rows together.
    """
    lines = str(text or "").splitlines()
    blocks: list[str] = []
    current: list[str] = []
    in_table = False

    def flush():
        nonlocal current
        if current:
            block = "\n".join(current).strip()
            if block:
                blocks.append(block)
        current = []

    for line in lines:
        is_table_line = "|" in line and line.count("|") >= 2
        if is_table_line:
            if current and not in_table:
                flush()
            in_table = True
            current.append(line)
            continue

        if in_table:
            flush()
            in_table = False

        if not line.strip():
            flush()
            continue

        current.append(line)

    flush()

    if len(blocks) <= 1 and len(text or "") > 6000:
        raw = str(text or "")
        chunks = []
        for start in range(0, len(raw), 3000):
            chunk = raw[start:start + 3000].strip()
            if chunk:
                chunks.append(chunk)
        return chunks

    return blocks

def split_oversized_markdown_section(section: dict, max_section_chars: int = 12000) -> list[dict]:
    text = section.get("text", "") or ""
    if len(text) <= max_section_chars:
        return [section]

    title = section.get("title") or extract_markdown_section_title(text)
    blocks = markdown_blocks_for_compaction(text)
    if not blocks:
        return [section]

    out: list[dict] = []
    current: list[str] = []
    current_len = 0
    part = 1

    def flush():
        nonlocal current, current_len, part
        if not current:
            return
        body = "\n\n".join(current).strip()
        if body:
            prefix = f"## {title} (part {part})\n\n" if title and not body.lstrip().startswith("#") else ""
            out.append({
                "index": section["index"] + (part / 1000),
                "title": title,
                "text": (prefix + body).strip(),
                "parentIndex": section["index"],
            })
        current = []
        current_len = 0
        part += 1

    for block in blocks:
        block_len = len(block)
        if current and current_len + block_len + 2 > max_section_chars:
            flush()
        if block_len > max_section_chars:
            flush()
            for start in range(0, block_len, max_section_chars):
                chunk = block[start:start + max_section_chars].strip()
                if chunk:
                    current = [chunk]
                    current_len = len(chunk)
                    flush()
            continue
        current.append(block)
        current_len += block_len + 2

    flush()
    return out or [section]

def split_markdown_into_compaction_sections(markdown: str) -> list[dict]:
    sections: list[dict] = []
    current: list[str] = []

    def flush():
        nonlocal current
        if current:
            text = "\n".join(current).strip()
            if text:
                sections.append({
                    "index": len(sections),
                    "title": extract_markdown_section_title(text),
                    "text": text,
                })
        current = []

    for line in str(markdown or "").splitlines():
        stripped = line.strip()
        starts_heading = bool(re.match(r"^#{1,6}\s+", stripped))
        is_rule = bool(re.match(r"^[-*_]{3,}$", stripped))

        if (starts_heading or is_rule) and current:
            flush()

        current.append(line)

        if is_rule:
            flush()

    flush()

    expanded: list[dict] = []
    for section in sections:
        expanded.extend(split_oversized_markdown_section(section))

    for idx, section in enumerate(expanded):
        section["index"] = idx
        section["chars"] = len(section.get("text", "") or "")
    return expanded

def score_markdown_compaction_section(text: str, title: str = "", index: int = 0) -> tuple[int, list[str], bool]:
    blob = f"{title}\n{text}".lower()
    score = 0
    hints: list[str] = []

    for phrase, weight, hint in MARKDOWN_COMPACTION_POSITIVE_SIGNALS:
        if phrase in blob:
            score += weight
            if hint not in hints:
                hints.append(hint)

    degree_hits = len(MARKDOWN_COMPACTION_DEGREE_RE.findall(text or ""))
    if degree_hits:
        score += min(18, degree_hits * 4)
        hints.append("degree/programme title")

    if re.search(r"^#{1,2}\s+", text or "", flags=re.MULTILINE):
        score += 3
        hints.append("heading")

    if re.search(r"^\s*\|.+\|\s*$", text or "", flags=re.MULTILINE):
        score += 12
        hints.append("table")

    if "source:" in blob and index == 0:
        score += 8
        hints.append("page context")

    noise_hits = sum(1 for phrase in MARKDOWN_COMPACTION_NOISE_SIGNALS if phrase in blob)
    has_useful_signal = score >= 8
    is_noise = noise_hits >= 2 and not has_useful_signal

    if is_noise:
        score -= min(20, noise_hits * 5)
        hints.append("noise")
    elif noise_hits and has_useful_signal:
        score -= min(6, noise_hits)

    score = max(0, score)
    return score, list(dict.fromkeys(hints))[:12], is_noise

def trim_markdown_section_for_budget(section: dict, budget: int) -> tuple[str, bool]:
    if budget <= 0:
        return "", False

    text = section.get("text", "") or ""
    if len(text) <= budget:
        return text, False

    title = section.get("title") or extract_markdown_section_title(text)
    marker = "<!-- Section trimmed for extraction budget -->\n"
    prefix = ""
    if title and not text.lstrip().startswith("#"):
        prefix = f"## {title}\n\n"

    remaining = budget - len(marker) - len(prefix) - 2
    if remaining <= 200:
        return (prefix + marker + text[:max(0, budget - len(prefix) - len(marker))]).strip(), True

    blocks = markdown_blocks_for_compaction(text)
    scored_blocks = []
    for idx, block in enumerate(blocks):
        block_score, _hints, _noise = score_markdown_compaction_section(
            block,
            title=title,
            index=idx,
        )
        scored_blocks.append((idx, block_score, block))

    chosen: list[tuple[int, str]] = []
    used = 0
    for idx, _score, block in sorted(scored_blocks, key=lambda item: (item[1], -item[0]), reverse=True):
        block_len = len(block) + 2
        if block_len > remaining:
            continue
        chosen.append((idx, block))
        used += block_len
        remaining -= block_len
        if remaining <= 200:
            break

    if not chosen:
        body = text[:max(0, budget - len(prefix) - len(marker) - 20)]
        return (prefix + marker + body).strip(), True

    body = "\n\n".join(block for _idx, block in sorted(chosen, key=lambda item: item[0]))
    return (prefix + marker + body).strip(), True

def compact_markdown_for_extraction(markdown: str, max_chars: int = MAX_EXTRACTION_MARKDOWN_CHARS) -> tuple[str, dict]:
    """
    Compact long extraction markdown without blindly truncating the beginning.

    Returns:
        compacted_markdown: str
        diagnostics: dict
    """
    raw = markdown or ""
    max_chars = int(max_chars or MAX_EXTRACTION_MARKDOWN_CHARS)

    base_diagnostics = {
        "enabled": True,
        "inputChars": len(raw),
        "outputChars": len(raw),
        "maxChars": max_chars,
        "inputSections": 0,
        "keptSections": 0,
        "droppedSections": 0,
        "wasCompacted": False,
        "topKeptSectionScores": [],
        "droppedReasonCounts": {},
        "trimmedSections": 0,
    }

    sections = split_markdown_into_compaction_sections(raw)
    base_diagnostics["inputSections"] = len(sections)

    if len(raw) <= max_chars:
        base_diagnostics["keptSections"] = len(sections)
        return raw, base_diagnostics

    enriched = []
    dropped_reason_counts = {
        "low_score": 0,
        "duplicate": 0,
        "noise": 0,
        "budget": 0,
    }
    seen_normalized: set[str] = set()

    for section in sections:
        text = section.get("text", "") or ""
        score, hints, is_noise = score_markdown_compaction_section(
            text,
            title=section.get("title", ""),
            index=int(section.get("index", 0)),
        )
        normalized = normalize_markdown_section_for_dedupe(text)
        is_duplicate = bool(normalized and len(normalized) > 80 and normalized in seen_normalized)
        if normalized and len(normalized) > 80:
            seen_normalized.add(normalized)

        section = dict(section)
        section.update({
            "score": score,
            "reasonHints": hints,
            "isNoise": is_noise,
            "isDuplicate": is_duplicate,
        })

        if is_duplicate:
            dropped_reason_counts["duplicate"] += 1
            continue
        if is_noise:
            dropped_reason_counts["noise"] += 1
            continue
        enriched.append(section)

    if not enriched:
        header = (
            "<!-- Compacted extraction markdown: no high-value sections were found; "
            "kept bounded section context only. -->\n\n"
        )
        compacted_blocks: list[str] = []
        remaining = max_chars - len(header)
        for section in sections:
            if remaining <= 300:
                break
            marker = f"<!-- Section {section.get('index', 0)} | fallback context -->\n"
            text, _was_trimmed = trim_markdown_section_for_budget(section, remaining - len(marker) - 2)
            if not text:
                continue
            block = marker + text.strip()
            if len(block) + 2 > remaining:
                continue
            compacted_blocks.append(block)
            remaining -= len(block) + 2
        compacted = (header + "\n\n".join(compacted_blocks)).strip()
        diagnostics = dict(base_diagnostics)
        diagnostics.update({
            "outputChars": len(compacted),
            "wasCompacted": True,
            "droppedSections": len(sections),
            "droppedReasonCounts": dropped_reason_counts,
        })
        return compacted, diagnostics

    for section in enriched:
        required = section["index"] == 0
        title_l = (section.get("title") or "").lower()
        if section["index"] <= 1 and any(x in title_l for x in ["university program data", "primary rendered page content"]):
            required = True
        section["required"] = required

    header = (
        "<!-- Compacted extraction markdown: selected high-value programme/course sections "
        f"from {len(raw)} input chars within {max_chars} chars. -->\n\n"
    )
    selected: list[dict] = []
    selected_ids: set[int] = set()
    remaining = max_chars - len(header)
    trimmed_sections = 0

    ranked = sorted(
        enriched,
        key=lambda s: (
            1 if s.get("required") else 0,
            int(s.get("score", 0)),
            -int(s.get("chars", 0)),
        ),
        reverse=True,
    )

    for section in ranked:
        if section["index"] in selected_ids:
            continue

        score = int(section.get("score", 0))
        if not section.get("required") and score < 3:
            dropped_reason_counts["low_score"] += 1
            continue

        marker_hints = ",".join((section.get("reasonHints") or [])[:4])
        marker = f"<!-- Section {section['index']} | score={score} | hints={marker_hints} -->\n"
        available = remaining - len(marker) - 2
        if available <= 300:
            dropped_reason_counts["budget"] += 1
            continue

        text, was_trimmed = trim_markdown_section_for_budget(section, available)
        if not text:
            dropped_reason_counts["budget"] += 1
            continue

        block = marker + text.strip()
        block_len = len(block) + 2
        if block_len > remaining:
            dropped_reason_counts["budget"] += 1
            continue

        kept = dict(section)
        kept["outputText"] = block
        kept["wasTrimmed"] = was_trimmed
        selected.append(kept)
        selected_ids.add(section["index"])
        remaining -= block_len
        if was_trimmed:
            trimmed_sections += 1

    selected.sort(key=lambda s: s["index"])
    output = header + "\n\n".join(section["outputText"] for section in selected)
    output = output.strip()

    if len(output) > max_chars:
        output = output[:max_chars].rstrip()

    kept_count = len(selected)
    dropped_total = max(0, len(sections) - kept_count)
    top_kept = sorted(selected, key=lambda s: int(s.get("score", 0)), reverse=True)[:8]
    diagnostics = dict(base_diagnostics)
    diagnostics.update({
        "outputChars": len(output),
        "keptSections": kept_count,
        "droppedSections": dropped_total,
        "wasCompacted": True,
        "topKeptSectionScores": [
            {
                "index": int(s.get("index", 0)),
                "score": int(s.get("score", 0)),
                "chars": int(s.get("chars", 0)),
                "reasonHints": list(s.get("reasonHints") or [])[:6],
            }
            for s in top_kept
        ],
        "droppedReasonCounts": {
            key: value for key, value in dropped_reason_counts.items() if value
        },
        "trimmedSections": trimmed_sections,
    })

    return output, diagnostics


def compact_detail_markdown_for_extraction(
    markdown: str,
    max_chars: int = 12000,
) -> tuple[str, dict]:
    """
    Detail-page compaction that runs even below the global extraction ceiling.

    It first removes low-value/noisy sections and repeated CTA blocks, then uses
    the existing score-aware budgeter. Programme facts and requirement sections
    retain their original order.
    """
    raw = str(markdown or "")
    target = max(2000, min(int(max_chars or 12000), MAX_EXTRACTION_MARKDOWN_CHARS))
    sections = split_markdown_into_compaction_sections(raw)
    kept: list[dict] = []
    dropped: list[dict] = []
    seen: set[str] = set()

    hard_noise = re.compile(
        r"\b(cookie|privacy|terms and conditions|accessibility|newsletter|follow us|"
        r"social media|open days?|live q&a|degree shows?|student life|accommodation|"
        r"related news|latest news|chat with us|request (a )?prospectus)\b",
        re.IGNORECASE,
    )
    repeated_cta = re.compile(
        r"^\s*(apply now|apply|enquire now|contact us|book an open day|download prospectus)\s*$",
        re.IGNORECASE,
    )

    for section in sections:
        text = section.get("text", "") or ""
        title = section.get("title", "") or ""
        normalized = normalize_markdown_section_for_dedupe(text)
        score, hints, is_noise = score_markdown_compaction_section(
            text,
            title=title,
            index=int(section.get("index", 0)),
        )
        detail_blob = f"{title}\n{text}".lower()
        for phrase, weight, hint in [
            ("cambridge", 8, "Cambridge English"),
            ("cae", 7, "CAE"),
            ("cpe", 7, "CPE"),
            ("about this course", 12, "course overview"),
            ("about the course", 12, "course overview"),
            ("application deadline", 12, "application deadline"),
            ("accreditation", 10, "accreditation"),
            ("assessment", 5, "assessment"),
        ]:
            if phrase in detail_blob:
                score += weight
                if hint not in hints:
                    hints.append(hint)
        cta_lines = [
            line for line in text.splitlines()
            if repeated_cta.match(re.sub(r"^[-*#\s]+", "", line).strip())
        ]
        noise_hits = len(hard_noise.findall(f"{title}\n{text}"))
        duplicate = bool(normalized and len(normalized) > 60 and normalized in seen)
        if normalized and len(normalized) > 60:
            seen.add(normalized)

        required = int(section.get("index", 0)) <= 1 or "source:" in text.lower()
        useful = score >= 7 or bool(MARKDOWN_COMPACTION_DEGREE_RE.search(text))
        drop_reason = ""
        if duplicate:
            drop_reason = "duplicate"
        elif is_noise and not required:
            drop_reason = "noise"
        elif noise_hits >= 2 and not useful and not required:
            drop_reason = "boilerplate"
        elif cta_lines and len("\n".join(cta_lines)) >= max(1, len(text) // 2) and not useful:
            drop_reason = "repeated_cta"
        elif score < 3 and not required and len(text) < 1200:
            drop_reason = "low_value"

        enriched = dict(section)
        enriched.update({"score": score, "reasonHints": hints})
        if drop_reason:
            enriched["dropReason"] = drop_reason
            dropped.append(enriched)
        else:
            kept.append(enriched)

    filtered = "\n\n".join(section.get("text", "") for section in kept).strip()
    if not filtered:
        filtered = raw

    compacted, budget_diagnostics = compact_markdown_for_extraction(
        filtered,
        max_chars=target,
    )
    diagnostics = dict(budget_diagnostics)
    diagnostics.update({
        "detailFocused": True,
        "inputChars": len(raw),
        "filteredChars": len(filtered),
        "outputChars": len(compacted),
        "inputSections": len(sections),
        "prefilterKeptSections": len(kept),
        "prefilterDroppedSections": len(dropped),
        "prefilterDroppedReasons": {
            reason: sum(1 for item in dropped if item.get("dropReason") == reason)
            for reason in sorted({item.get("dropReason") for item in dropped if item.get("dropReason")})
        },
        "wasCompacted": len(compacted) < len(raw),
    })
    return compacted, diagnostics
