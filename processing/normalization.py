import re

from config import NORMALIZE_PROGRAM_TITLE_AWARD_ORDER

CATALOG_FEE_AMOUNT_RE = re.compile(
    r"""
    (?:
        (?P<prefix>
            GBP|USD|EUR|AUD|CAD|SGD|MYR|JPY|INR|NZD|HKD|RM|
            US\$|A\$|C\$|S\$|NZ\$|HK\$|£|€|¥|₹|\$
        )
        \s*
        (?P<amount>\d+(?:[,\s]\d{3})*(?:\.\d{1,2})?)
    )
    |
    (?:
        (?P<suffix_amount>\d+(?:[,\s]\d{3})*(?:\.\d{1,2})?)
        \s*
        (?P<suffix>GBP|USD|EUR|AUD|CAD|SGD|MYR|JPY|INR|NZD|HKD)
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

CATALOG_NON_TUITION_FEE_RE = re.compile(
    r"\b(application|acceptance|reservation|registration|enrolment|enrollment|"
    r"deposit|booking|administration|admin)\s+fee\b",
    re.IGNORECASE,
)


def clean_catalog_fee_values(value: str) -> str:
    """
    Reduce catalog fee prose to visible currency amounts without calculating.

    Audit mode keeps its richer, separately scoped fee fields; this helper is
    intentionally for the lightweight catalog ``fees`` column only.
    """
    text = " ".join(str(value or "").replace("\n", " | ").split()).strip()
    if not text:
        return ""

    values: list[str] = []
    seen: set[str] = set()
    for match in CATALOG_FEE_AMOUNT_RE.finditer(text):
        context_start = max(
            text.rfind("|", 0, match.start()),
            text.rfind(";", 0, match.start()),
            text.rfind(".", 0, match.start()),
        )
        local_prefix = text[context_start + 1:match.start()]
        nearest_label = local_prefix[-80:]
        if (
            CATALOG_NON_TUITION_FEE_RE.search(nearest_label)
            and not re.search(r"\b(tuition|course)\s+fees?\b", nearest_label, re.IGNORECASE)
        ):
            continue

        currency = match.group("prefix") or match.group("suffix") or ""
        amount = match.group("amount") or match.group("suffix_amount") or ""
        currency = currency.upper()
        symbol_currency = currency in {"£", "€", "¥", "₹", "$"} or currency.endswith("$")
        cleaned = (
            f"{currency}{amount}"
            if symbol_currency
            else f"{currency} {amount}"
        )
        dedupe_key = cleaned.lower()
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        values.append(cleaned)

    return " / ".join(values)

TRAILING_PROGRAM_AWARD_RE = re.compile(
    r"""
    ^(?P<subject>.+?)
    [\s,–—-]+
    (?P<award>
        (?:
            BSc|BA|BEng|BBA|BComm|LLB|BEd|BArch|
            MSc|MA|MBA|MEng|MRes|MPhil|LLM|MPH|
            PhD|DPhil|DBA|EdD|MD|
            PgDip|PGDip|PgCert|PGCert|HND|HNC
        )
        (?:
            \s*\((?:Hons?|Honours?|Honors?)\)|
            \s+(?:Hons?|Honours?|Honors?)
        )?
    )
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)

LEADING_PROGRAM_AWARD_RE = re.compile(
    r"""
    ^\s*
    (?:
        BSc|BA|BEng|BBA|BComm|LLB|BEd|BArch|
        MSc|MA|MBA|MEng|MRes|MPhil|LLM|MPH|
        PhD|DPhil|DBA|EdD|MD|
        PgDip|PGDip|PgCert|PGCert|HND|HNC
    )
    \b
    """,
    re.IGNORECASE | re.VERBOSE,
)

AWARD_CANONICAL_CASE = {
    "bsc": "BSc",
    "ba": "BA",
    "beng": "BEng",
    "bba": "BBA",
    "bcomm": "BComm",
    "llb": "LLB",
    "bed": "BEd",
    "barch": "BArch",
    "msc": "MSc",
    "ma": "MA",
    "mba": "MBA",
    "meng": "MEng",
    "mres": "MRes",
    "mphil": "MPhil",
    "llm": "LLM",
    "mph": "MPH",
    "phd": "PhD",
    "dphil": "DPhil",
    "dba": "DBA",
    "edd": "EdD",
    "md": "MD",
    "pgdip": "PgDip",
    "pgcert": "PgCert",
    "hnd": "HND",
    "hnc": "HNC",
}


def clean_programme_title(title: str) -> tuple[str, str]:
    """
    Remove only clearly dangling terminal punctuation from a programme title.
    Complete parentheticals such as (Hons) and (Online) are preserved.
    """
    original = " ".join(str(title or "").split()).strip()
    cleaned = original
    reasons: list[str] = []

    while cleaned.endswith("(") and cleaned.count("(") > cleaned.count(")"):
        cleaned = cleaned[:-1].rstrip()
        reasons.append("dangling trailing parenthesis")

    stripped = re.sub(r"\s*[|\-:\/]+\s*$", "", cleaned).rstrip()
    if stripped != cleaned:
        cleaned = stripped
        reasons.append("dangling trailing separator")

    cleaned = " ".join(cleaned.split()).strip()
    return cleaned, "; ".join(reasons)

def canonicalise_program_award(award: str) -> str:
    """
    Preserve the source award meaning while making common degree casing cleaner.
    Does not infer or add awards.
    """
    value = " ".join(str(award or "").split()).strip()
    if not value:
        return ""

    match = re.match(
        r"^(?P<degree>BSc|BA|BEng|BBA|BComm|LLB|BEd|BArch|MSc|MA|MBA|MEng|MRes|MPhil|LLM|MPH|PhD|DPhil|DBA|EdD|MD|PgDip|PGDip|PgCert|PGCert|HND|HNC)\b(?P<honours>.*)$",
        value,
        flags=re.IGNORECASE,
    )
    if not match:
        return value

    degree_raw = match.group("degree") or ""
    honours_raw = match.group("honours") or ""

    degree = AWARD_CANONICAL_CASE.get(degree_raw.lower(), degree_raw)

    if re.search(r"hons?|honours?|honors?", honours_raw, flags=re.IGNORECASE):
        return f"{degree} Honours"

    return degree

def normalize_program_title_award_order(title: str) -> str:
    """
    Move a clearly trailing degree award to the front of a programme title.

    Examples:
    - "Applied Biomedical Science BSc Honours" -> "BSc Honours Applied Biomedical Science"
    - "Cyber Security MSc" -> "MSc Cyber Security"
    - "Mechanical Engineering MEng" -> "MEng Mechanical Engineering"

    Conservative by design:
    - Does not infer missing awards.
    - Does not change titles already starting with an award.
    - Does not change titles unless a recognized award appears at the very end.
    - Can be disabled with NORMALIZE_PROGRAM_TITLE_AWARD_ORDER=0.
    """
    value = " ".join(str(title or "").split()).strip()
    if not value or not NORMALIZE_PROGRAM_TITLE_AWARD_ORDER:
        return value

    if LEADING_PROGRAM_AWARD_RE.search(value):
        return value

    match = TRAILING_PROGRAM_AWARD_RE.match(value)
    if not match:
        return value

    subject = " ".join((match.group("subject") or "").split()).strip(" -–—,:;")
    award = canonicalise_program_award(match.group("award") or "")

    if len(subject) < 3 or not award:
        return value

    normalized = f"{award} {subject}".strip()

    if normalized.lower() == value.lower():
        return value

    return normalized
