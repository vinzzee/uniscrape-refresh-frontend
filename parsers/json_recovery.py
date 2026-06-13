import json
import re


def extract_json_payload_from_model_text(text: str):
    """
    Parse JSON from raw or fenced model text.
    """
    clean = str(text or "").strip()
    if not clean:
        raise ValueError("Model returned an empty response.")

    fence_match = re.search(
        r"```(?:json)?\s*([\s\S]*?)\s*```",
        clean,
        flags=re.IGNORECASE,
    )
    if fence_match:
        clean = fence_match.group(1).strip()
    else:
        clean = re.sub(r"^```(?:json)?\s*", "", clean, flags=re.IGNORECASE).strip()
        clean = re.sub(r"\s*```$", "", clean).strip()

    try:
        return json.loads(clean)
    except json.JSONDecodeError:
        pass

    object_start = clean.find("{")
    object_end = clean.rfind("}")
    array_start = clean.find("[")
    array_end = clean.rfind("]")

    candidates = []
    if object_start != -1 and object_end > object_start:
        candidates.append(clean[object_start:object_end + 1])
    if array_start != -1 and array_end > array_start:
        candidates.append(clean[array_start:array_end + 1])

    last_error = None
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError as exc:
            last_error = exc

    raise ValueError(f"Could not parse catalog JSON response: {last_error or 'no JSON object/array found'}")


def extract_balanced_json_objects_from_text(text: str, max_objects: int = 1000) -> list[str]:
    """
    Extract balanced JSON object substrings from model text.

    This captures nested objects too, which is important for catalog responses
    shaped like {"catalogRows": [{...}, {...}]} when the outer wrapper JSON is
    malformed but individual row objects are still valid.
    """
    source = str(text or "")
    objects: list[str] = []

    stack: list[int] = []
    in_string = False
    escape = False

    for index, char in enumerate(source):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue

        if char == '"':
            in_string = True
            continue

        if char == "{":
            stack.append(index)
            continue

        if char == "}":
            if not stack:
                continue

            start = stack.pop()
            candidate = source[start:index + 1]

            # Store every balanced object, including nested row objects.
            objects.append(candidate)

            if len(objects) >= max_objects:
                break

    # Smaller/nested objects are usually the useful row objects. Put them first.
    objects.sort(key=len)

    return objects


def safe_parse_json_text(text: str):
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        return None
