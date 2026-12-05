"""A citation is accepted only when the quote is the stored page text.

Offsets are character indexes into the page row, not PDF coordinates. The
parser does not collapse spaces, so those indexes still land on the characters
the analyst can read. A quote that fails this check is unverified and is not
an input to a formula.
"""


def citation_matches(page_text: str, start: int | None, end: int | None, quote: str | None) -> bool:
    if quote is None or start is None or end is None:
        return False
    if start < 0 or end < start or end > len(page_text):
        return False
    return page_text[start:end] == quote


def locate_quote(page_text: str, quote: str) -> tuple[int, int] | None:
    """Find a verbatim quote and return the offsets the citation check accepts."""
    if not quote:
        return None
    start = page_text.find(quote)
    if start < 0:
        return None
    end = start + len(quote)
    if not citation_matches(page_text, start, end, quote):
        return None
    return start, end
