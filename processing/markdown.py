import re


def text_from_html(html: str, limit: int = 80_000) -> str:
    if not html:
        return ""
    plain = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.IGNORECASE)
    plain = re.sub(r"<style[\s\S]*?</style>", " ", plain, flags=re.IGNORECASE)
    plain = re.sub(r"<noscript[\s\S]*?</noscript>", " ", plain, flags=re.IGNORECASE)
    plain = re.sub(r"<[^>]+>", " ", plain)
    plain = re.sub(r"\s{2,}", " ", plain).strip()
    return plain[:limit]
