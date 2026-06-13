def preparse_program_blocks(markdown: str) -> str:
    """
    Detect and reformat repeated program card structures in extraction markdown.
    If the markdown already contains clearly structured API-extracted records
    (## Program blocks with Name: fields) leave it untouched.
    Otherwise attempt to identify repeated card patterns and reformat them.
    Returns cleaned markdown ready for model extraction.
    """
    import re as _re

    if not markdown or not markdown.strip():
        return markdown

    # If we already have well-structured program blocks from API capture, do not touch them.
    existing_blocks = len(_re.findall(r"^Name:\s*.+", markdown, _re.MULTILINE))
    if existing_blocks >= 5:
        return markdown

    # Detect degree abbreviations followed by program names as candidate headings.
    # This intentionally stays conservative so we do not rewrite normal prose.
    degree_line_pattern = _re.compile(
        r"^\s*([^\n]{0,120}?\b(?:BSc|BA|BEng|BBA|LLB|BEd|MSc|MA|MBA|MEng|MRes|MPhil|LLM|PhD|DPhil|DBA|"
        r"HND|HNC|PgDip|PgCert|Foundation|Diploma|Certificate)\b[^\n]{0,180})\s*$",
        _re.MULTILINE
    )

    raw_degree_lines = degree_line_pattern.findall(markdown)

    # Clean and deduplicate candidate titles.
    degree_lines: list[str] = []
    seen: set[str] = set()

    reject_fragments = [
        "cookie", "privacy", "terms", "navigation", "menu", "footer", "login",
        "sign in", "newsletter", "follow us", "contact us", "apply now",
    ]

    for line in raw_degree_lines:
        clean_line = " ".join(str(line).split()).strip(" -|•\t")
        if not clean_line:
            continue
        if len(clean_line) < 4 or len(clean_line) > 220:
            continue

        lower = clean_line.lower()
        if any(fragment in lower for fragment in reject_fragments):
            continue

        key = lower
        if key in seen:
            continue

        seen.add(key)
        degree_lines.append(clean_line)

    # Only reformat if we found a reasonable number of degree/title-like lines.
    if len(degree_lines) < 3:
        return markdown

    blocks = ["# Pre-parsed program records", ""]
    blocks.append(f"Found {len(degree_lines)} likely program titles. Extracted below.")
    blocks.append("")

    for i, line in enumerate(degree_lines[:400], start=1):
        blocks.append(f"## Program {i}")
        blocks.append(f"Name: {line}")
        blocks.append("")

    preparsed = "\n".join(blocks).strip()

    # Prepend the preparsed section and keep original markdown for context.
    combined = preparsed + "\n\n# Original rendered content for reference\n\n" + markdown

    return combined
