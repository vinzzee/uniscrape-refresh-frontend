import json
from typing import Optional

from processing.normalization import normalize_program_title_award_order
from parsers.json_recovery import extract_balanced_json_objects_from_text
from schemas import ExtractedProgram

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

def extracted_program_field_names() -> set[str]:
    fields = getattr(ExtractedProgram, "model_fields", None)
    if isinstance(fields, dict):
        return set(fields.keys())

    fields = getattr(ExtractedProgram, "__fields__", None)
    if isinstance(fields, dict):
        return set(fields.keys())

    return set(getattr(ExtractedProgram, "__annotations__", {}).keys())


def validate_extracted_programs(
    raw_programs: list,
    max_programmes: Optional[int] = None,
) -> list[ExtractedProgram]:
    validated: list[ExtractedProgram] = []
    seen: set[tuple[str, str]] = set()
    allowed_fields = extracted_program_field_names()

    for item in raw_programs or []:
        if not isinstance(item, dict):
            continue

        name = str(item.get("name", "") or "").strip()
        if not name:
            continue

        name = normalize_program_title_award_order(name)

        cleaned = {
            key: str(value) if value is not None else ""
            for key, value in item.items()
            if key in allowed_fields
        }
        cleaned["name"] = name

        try:
            program = ExtractedProgram(**cleaned)
        except Exception:
            continue

        dedupe_key = (program.name.lower().strip(), program.level.lower().strip())
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        validated.append(program)

        if max_programmes is not None and len(validated) >= int(max_programmes):
            break

    return validated
