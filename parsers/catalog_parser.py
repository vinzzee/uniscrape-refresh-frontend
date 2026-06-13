import json
import re

from config import NORMALIZE_PROGRAM_TITLE_AWARD_ORDER
from parsers.json_recovery import (
    extract_json_payload_from_model_text,
    extract_balanced_json_objects_from_text,
)
from schemas import CatalogCourseRow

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

def normalize_catalog_level_of_study(value: str, course_name: str = "") -> str:
    raw = " ".join(f"{value or ''} {course_name or ''}".split()).lower()
    explicit = str(value or "").strip()
    explicit_l = explicit.lower()

    allowed = {
        "bachelors": "Bachelors",
        "masters": "Masters",
        "phd": "PhD",
        "other": "Other",
        "unknown": "Unknown",
    }
    if explicit_l in allowed:
        return allowed[explicit_l]

    if re.search(r"\b(ba|bsc|beng|bba|llb|bachelor|undergraduate)\b", raw):
        return "Bachelors"
    if re.search(r"\b(ma|msc|meng|mba|llm|mres|master|postgraduate taught)\b", raw):
        return "Masters"
    if re.search(r"\b(phd|dphil|doctorate|doctoral)\b", raw):
        return "PhD"
    if re.search(r"\b(foundation|diploma|certificate|short course|cpd|pre-sessional|presessional)\b", raw):
        return "Other"
    return "Unknown"

def catalog_row_field_value(item: dict, *keys: str) -> str:
    if not isinstance(item, dict):
        return ""
    lower = {str(k).lower(): v for k, v in item.items()}
    for key in keys:
        value = item.get(key)
        if value is None:
            value = lower.get(str(key).lower())
        if value is None:
            continue
        if isinstance(value, (dict, list)):
            continue
        text = " ".join(str(value).split()).strip()
        if text:
            return text
    return ""

def coerce_catalog_rows_from_payload(
    payload,
    source_url: str = "",
    max_rows: int = 500,
) -> tuple[list[CatalogCourseRow], list[str], int]:
    from urllib.parse import urljoin

    warnings: list[str] = []
    raw_rows = []

    if isinstance(payload, dict):
        for key in ["catalogRows", "catalog_rows", "rows", "courses", "programmes", "programs"]:
            value = payload.get(key)
            if isinstance(value, list):
                raw_rows = value
                break
        if not raw_rows and all(k in payload for k in ["courseName", "levelOfStudy"]):
            raw_rows = [payload]
    elif isinstance(payload, list):
        raw_rows = payload
    else:
        warnings.append("Catalog response JSON was not an object or array.")

    rows: list[CatalogCourseRow] = []
    seen: set[tuple[str, str]] = set()
    deduped = 0

    for item in raw_rows or []:
        if not isinstance(item, dict):
            warnings.append("Skipped non-object catalog row.")
            continue

        course_name = catalog_row_field_value(item, "courseName", "course_name", "name", "course", "programme", "program")
        course_name = normalize_program_title_award_order(course_name)
        course_url = catalog_row_field_value(item, "courseUrl", "course_url", "url", "href", "link")
        if course_url and source_url:
            try:
                course_url = urljoin(source_url, course_url)
            except Exception:
                pass

        row = CatalogCourseRow(
            courseName=course_name,
            universityName=catalog_row_field_value(item, "universityName", "university_name", "institution", "provider"),
            courseUrl=course_url,
            levelOfStudy=normalize_catalog_level_of_study(
                catalog_row_field_value(item, "levelOfStudy", "level_of_study", "level", "studyLevel"),
                course_name,
            ),
            credits=catalog_row_field_value(item, "credits", "credit"),
            creditsUnit=catalog_row_field_value(item, "creditsUnit", "credits_unit", "creditUnit", "credit_unit"),
            duration=catalog_row_field_value(item, "duration", "length"),
            fees=catalog_row_field_value(item, "fees", "fee", "tuition", "tuitionFees", "tuition_fees"),
            location=catalog_row_field_value(
                item,
                "location",
                "campus",
                "campusLocation",
                "campus_location",
                "studyLocation",
                "study_location",
                "deliveryLocation",
                "delivery_location",
                "place",
                "city",
            ),
            language=catalog_row_field_value(
                item,
                "language",
                "languageOfInstruction",
                "language_of_instruction",
                "languageOfDelivery",
                "language_of_delivery",
                "teachingLanguage",
                "teaching_language",
                "instructionLanguage",
                "instruction_language",
                "deliveryLanguage",
                "delivery_language",
            ),
            modeOfStudy=catalog_row_field_value(
                item,
                "modeOfStudy",
                "mode_of_study",
                "studyMode",
                "study_mode",
                "mode",
                "deliveryMode",
                "delivery_mode",
                "delivery",
                "studyMethod",
                "study_method",
                "attendanceMode",
                "attendance_mode",
                "learningMode",
                "learning_mode",
            ),
        )
        if not any([
            row.courseName,
            row.universityName,
            row.courseUrl,
            row.credits,
            row.duration,
            row.fees,
        ]):
            continue

        key = (
            re.sub(r"\s+", " ", row.courseName.lower()).strip(),
            row.courseUrl.lower().rstrip("/"),
        )
        if not key[0] and not key[1]:
            continue
        if key in seen:
            deduped += 1
            continue
        seen.add(key)
        rows.append(row)

        if len(rows) >= max_rows:
            warnings.append(f"Catalog rows capped at {max_rows}.")
            break

    return rows, warnings, deduped

def recover_programme_objects_from_jsonish_text(
    text: str,
    max_programmes: int = 500,
) -> list[dict]:
    """
    Best-effort recovery for audit mode when the model returns malformed JSON.

    This salvages valid programme objects from a broken JSON array instead of
    failing the entire extraction. It does not repair malformed objects.
    """
    recovered: list[dict] = []

    for object_text in extract_balanced_json_objects_from_text(
        text,
        max_objects=max_programmes * 3,
    ):
        try:
            obj = json.loads(object_text)
        except json.JSONDecodeError:
            continue

        if not isinstance(obj, dict):
            continue

        # Programme rows should at least have a name/title-like field.
        if not any(key in obj for key in ["name", "programName", "programmeName", "title"]):
            continue

        recovered.append(obj)

        if len(recovered) >= max_programmes:
            break

    return recovered

def coerce_catalog_rows_from_jsonish_text(
    text: str,
    source_url: str = "",
    max_rows: int = 500,
) -> tuple[list[CatalogCourseRow], list[str], int]:
    """
    Best-effort catalog parser fallback.

    Used only when the model's outer JSON is invalid. It tries to salvage valid
    row objects from the response instead of failing the entire catalog run.
    """
    warnings: list[str] = []
    recovered_items: list[dict] = []
    skipped = 0

    for object_text in extract_balanced_json_objects_from_text(text, max_objects=max_rows * 3):
        try:
            obj = json.loads(object_text)
        except json.JSONDecodeError:
            skipped += 1
            continue

        if not isinstance(obj, dict):
            skipped += 1
            continue

        # Skip wrapper objects like {"catalogRows": [...]} here because the strict
        # parser already handles valid wrappers. This fallback is for row objects.
        if any(key in obj for key in [
            "courseName",
            "course_name",
            "name",
            "course",
            "programme",
            "program",
            "courseUrl",
            "course_url",
            "url",
            "levelOfStudy",
            "level_of_study",
            "credits",
            "duration",
            "fees",
        ]):
            recovered_items.append(obj)
        else:
            skipped += 1

        if len(recovered_items) >= max_rows:
            break

    if skipped:
        warnings.append(f"Recovered catalog rows from malformed JSON; skipped {skipped} malformed/non-row object(s).")

    if not recovered_items:
        warnings.append("Could not recover any valid catalog row objects from malformed JSON.")
        return [], warnings, 0

    rows, row_warnings, deduped = coerce_catalog_rows_from_payload(
        recovered_items,
        source_url=source_url,
        max_rows=max_rows,
    )
    warnings.extend(row_warnings)
    return rows, warnings, deduped

def parse_catalog_model_response(text: str) -> list[CatalogCourseRow]:
    payload = extract_json_payload_from_model_text(text)
    rows, _warnings, _deduped = coerce_catalog_rows_from_payload(payload)
    return rows
